# SPDX-License-Identifier: AGPL-3.0-or-later
"""Turns checked values into the words that start a command-line program.

The server and the app helper use this same file, so it needs nothing but the standard library. A
command is an ``AppCommand`` or the same data as a dictionary. No shell is involved: every value stays
inside one word, and a value can never become an option of its own.

``params``, ``inputs``, ``outputs`` and ``limits`` mean what they mean in templates/cli-wrapper/command.yaml.
These keys are added:

params and inputs
  ``flag``       words that stand before the value, only when a value is given: ``--width 80``. A flag that
                 ends with ``=`` is joined with its value in one word: ``--color=always``. ``joined`` does the
                 same for any flag: ``-O`` and ``2`` become ``-O2``.
  ``optional``   a param that is not given is left out. ``default`` is then only information.
                 (An input uses ``required: false``, as before.)
  ``repeat``     the value is a list. The flag stands before each item, or once when ``together`` is true.
                 ``min_items`` and ``max_items`` (100) limit the list.
params only
  ``switch``     a word that is added alone when the value is true. With type integer it is added that often.
inputs only
  ``stdin``      the file is given to the program as standard input and is no word.
  ``extensions`` ``["*"]`` allows every ending.
outputs
  ``kind``       ``file``, ``folder`` (every file in it is a result), ``printed`` (what the program prints is
                 saved as the output) or ``none``. For ``file``, all files that ``glob`` finds in the job
                 folder are results.
  ``name``       name of the output inside the job folder. ``name_from`` names a param that may change it.
  ``flag``       words before ``{output}``, joined when it ends with ``=``.

In ``argv`` the word ``{options}`` marks where flags and switches go; without it they follow at the end. A
flag or switch whose param has its own placeholder in ``argv`` stays at that place.
"""
from __future__ import annotations

import json
import math
import re
from typing import Any

NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
RESERVED = frozenset({"options", "output"})
TYPES = frozenset({"integer", "number", "string", "boolean", "enum"})
KINDS = frozenset({"file", "folder", "printed", "none"})
MAX_WORDS = 4096
MAX_WORD_CHARS = 32_000
MAX_TOTAL_CHARS = 500_000
MAX_LIST_ITEMS = 100
MAX_INPUT_BYTES = 250_000_000
_PLACEHOLDER = re.compile(r"^\{([A-Za-z][A-Za-z0-9_]*)\}$")
_FILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,119}$")
_EXTENSION = re.compile(r"^\.[A-Za-z0-9]{1,12}$")
_NUMBERED = re.compile(r"^(.+)_([2-9]|[1-9][0-9])$")


class CommandInputError(ValueError):
    """The command or a value for it is not acceptable. The text can be shown to a person."""


def _part(command: Any, name: str) -> Any:
    value = command.get(name) if isinstance(command, dict) else getattr(command, name, None)
    return value if value is not None else ([] if name == "argv" else {})


def _whole(value: Any, label: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise CommandInputError(f"{label} must be a whole number between {low} and {high}.")
    return value


def _number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise CommandInputError(f"{label} must be a number.")
    return value


def _fixed_word(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 4096 or "\x00" in value:
        raise CommandInputError(f"{label} must be a word.")
    return value


def check_command(command: Any) -> None:
    """Checks a description of a command, also one that a person or an assistant has changed."""
    argv, params, inputs, outputs, limits = (
        _part(command, name) for name in ("argv", "params", "inputs", "outputs", "limits")
    )
    if not isinstance(argv, list) or len(argv) > 128:
        raise CommandInputError("argv must be a list of at most 128 words.")
    if not all(isinstance(item, dict) for item in (params, inputs, outputs, limits)):
        raise CommandInputError("params, inputs, outputs and limits must be objects.")
    names = [*params, *inputs]
    if any(not isinstance(name, str) or not NAME.fullmatch(name) or name in RESERVED for name in names):
        raise CommandInputError("Names of params and inputs are simple words; options and output are taken.")
    if len(names) != len(set(names)):
        raise CommandInputError("A param and an input need different names.")
    for name, spec in params.items():
        _check_param(name, spec, params)
    for name, spec in inputs.items():
        _check_input(name, spec)
    if sum(bool(spec.get("stdin")) for spec in inputs.values()) > 1:
        raise CommandInputError("Only one input can be the standard input.")
    _check_outputs(outputs, params)
    if "timeout_seconds" in limits and not 0.1 <= _number(limits["timeout_seconds"], "limits.timeout_seconds") <= 86_400:
        raise CommandInputError("limits.timeout_seconds must be between 0.1 and 86400.")
    for key in ("max_output_bytes", "max_concurrent_jobs"):
        if key in limits:
            _whole(limits[key], f"limits.{key}", 1, 10**12)
    seen: set[str] = set()
    for word in argv:
        _fixed_word(word, "A word of argv")
        match = _PLACEHOLDER.fullmatch(word)
        if not match:
            if "{" in word or "}" in word:
                raise CommandInputError("A placeholder must be a whole word of argv.")
            continue
        name = match.group(1)
        if name not in RESERVED and name not in names:
            raise CommandInputError(f"argv names {name}, which is not described.")
        if name in seen:
            raise CommandInputError(f"argv uses {name} twice.")
        seen.add(name)
    for name, spec in params.items():
        if name not in seen and not spec.get("flag") and not spec.get("switch") and name != outputs.get("name_from") \
                and not any("derive" in other and other["derive"].get("from") == name for other in params.values()):
            raise CommandInputError(f"params.{name} has no place: give it a flag, a switch or a placeholder.")
    for name, spec in inputs.items():
        if name not in seen and not spec.get("flag") and not spec.get("stdin"):
            raise CommandInputError(f"inputs.{name} has no place: give it a flag, a placeholder or stdin.")


def _joined(spec: dict[str, Any]) -> bool:
    return bool(spec.get("flag")) and (bool(spec.get("joined")) or str(spec["flag"]).endswith("="))


def _check_list(label: str, spec: dict[str, Any]) -> None:
    if "flag" in spec:
        _fixed_word(spec["flag"], f"{label}.flag")
    for key in ("optional", "repeat", "together", "required", "stdin", "joined", "allow_leading_dash"):
        if key in spec and not isinstance(spec[key], bool):
            raise CommandInputError(f"{label}.{key} must be true or false.")
    if spec.get("together") and _joined(spec):
        raise CommandInputError(f"{label} cannot join one flag with several values.")
    low = _whole(spec.get("min_items", 0), f"{label}.min_items", 0, MAX_LIST_ITEMS)
    _whole(spec.get("max_items", MAX_LIST_ITEMS), f"{label}.max_items", max(low, 1), MAX_LIST_ITEMS)


def _check_param(name: str, spec: Any, params: dict[str, Any]) -> None:
    label = f"params.{name}"
    if not isinstance(spec, dict) or spec.get("type") not in TYPES:
        raise CommandInputError(f"{label} needs a type: {', '.join(sorted(TYPES))}.")
    _check_list(label, spec)
    if "switch" in spec:
        _fixed_word(spec["switch"], f"{label}.switch")
        if spec["type"] not in {"boolean", "integer"} or "flag" in spec or spec.get("repeat"):
            raise CommandInputError(f"{label}: a switch is true or false, or a count, and has no flag.")
    if "derive" in spec:
        source = spec["derive"].get("from") if isinstance(spec["derive"], dict) else None
        form = spec["derive"].get("format") if isinstance(spec["derive"], dict) else None
        if source not in params or "derive" in params[source] or params[source].get("repeat") \
                or not isinstance(form, str) or form.count("{value}") != 1:
            raise CommandInputError(f"{label}.derive must name another param and a format with one {{value}}.")
    if (spec["type"] == "enum" or "enum" in spec) and (
        not isinstance(spec.get("enum"), list) or not spec["enum"] or any(not isinstance(item, str) for item in spec["enum"])
    ):
        raise CommandInputError(f"{label}.enum must be a list of texts.")
    for key in ("min", "max"):
        if key in spec:
            _number(spec[key], f"{label}.{key}")
    if "min" in spec and "max" in spec and spec["min"] > spec["max"]:
        raise CommandInputError(f"{label}: min is larger than max.")
    for key in ("min_length", "max_length"):
        if key in spec:
            _whole(spec[key], f"{label}.{key}", 0, MAX_WORD_CHARS)
    if spec.get("pattern") is not None:
        try:
            re.compile(str(spec["pattern"]))
        except re.error as exc:
            raise CommandInputError(f"{label}.pattern is invalid.") from exc


def _check_input(name: str, spec: Any) -> None:
    label = f"inputs.{name}"
    if not isinstance(spec, dict):
        raise CommandInputError(f"{label} must be an object.")
    _check_list(label, spec)
    if spec.get("stdin") and (spec.get("flag") or spec.get("repeat")):
        raise CommandInputError(f"{label}: standard input is one file without a flag.")
    endings = spec.get("extensions", ["*"])
    if not isinstance(endings, list) or not endings or any(
        not isinstance(item, str) or (item != "*" and not _EXTENSION.fullmatch(item)) for item in endings
    ):
        raise CommandInputError(f"{label}.extensions must be a list such as [\".png\"], or [\"*\"].")
    if "max_bytes" in spec:
        _whole(spec["max_bytes"], f"{label}.max_bytes", 1, MAX_INPUT_BYTES)


def _check_outputs(outputs: dict[str, Any], params: dict[str, Any]) -> None:
    pattern = outputs.get("glob", "*")
    if not isinstance(pattern, str) or not pattern or pattern.startswith("/") or "\\" in pattern or "\x00" in pattern \
            or any(part in {".", ".."} for part in pattern.split("/")):
        raise CommandInputError("outputs.glob must stay inside the job folder.")
    if outputs.get("kind", "file") not in KINDS:
        raise CommandInputError(f"outputs.kind is one of {', '.join(sorted(KINDS))}.")
    if "flag" in outputs:
        _fixed_word(outputs["flag"], "outputs.flag")
    if "name" in outputs:
        _output_file_name(outputs["name"], "outputs.name")
    source = outputs.get("name_from")
    if source is not None and (source not in params or params[source]["type"] != "string"):
        raise CommandInputError("outputs.name_from must name a param with type string.")


def _output_file_name(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _FILE_NAME.fullmatch(value) or ".." in value or value.endswith((".", " ")):
        raise CommandInputError(f"{label} must be a plain file name such as result.txt.")
    return value


def _value(label: str, spec: dict[str, Any], value: Any) -> str:
    """Checks one value and gives its text."""
    kind = spec["type"]
    if kind == "integer":
        value = _whole(value, label, math.ceil(spec.get("min", -(2**53))), math.floor(spec.get("max", 2**53)))
        text = str(value)
    elif kind == "number":
        value = _number(value, label)
        if not spec.get("min", -math.inf) <= value <= spec.get("max", math.inf):
            raise CommandInputError(f"{label} must be between {spec.get('min', 'any')} and {spec.get('max', 'any')}.")
        text = str(int(value)) if float(value).is_integer() and abs(value) < 1e15 else repr(float(value))
    elif kind == "boolean":
        if not isinstance(value, bool):
            raise CommandInputError(f"{label} must be true or false.")
        text = "true" if value else "false"
    else:
        if not isinstance(value, str):
            raise CommandInputError(f"{label} must be a text.")
        if "enum" in spec and value not in spec["enum"]:
            raise CommandInputError(f"{label} must be one of: {', '.join(spec['enum'][:30])}.")
        if not spec.get("min_length", 0) <= len(value) <= spec.get("max_length", MAX_WORD_CHARS):
            raise CommandInputError(f"{label} is too short or too long.")
        if spec.get("pattern") is not None and re.fullmatch(str(spec["pattern"]), value) is None:
            raise CommandInputError(f"{label} does not have the expected form.")
        text = value
    if "\x00" in text:
        raise CommandInputError(f"{label} may not contain NUL.")
    # A joined flag keeps the value inside its own word, so a dash there can never start an option.
    if text.startswith("-") and not _joined(spec) and not spec.get("allow_leading_dash"):
        raise CommandInputError(f"{label} may not start with a dash.")
    return text


def _items(label: str, spec: dict[str, Any], value: Any) -> list[Any]:
    if not spec.get("repeat"):
        return [value]
    if not isinstance(value, (list, tuple)):
        raise CommandInputError(f"{label} must be a list.")
    low, high = spec.get("min_items", 0), spec.get("max_items", MAX_LIST_ITEMS)
    if not low <= len(value) <= high:
        raise CommandInputError(f"{label} needs between {low} and {high} items.")
    return list(value)


def _flagged(spec: dict[str, Any], values: list[str]) -> list[str]:
    flag = str(spec.get("flag") or "")
    if not flag or not values:
        return values
    if _joined(spec):
        return [flag + value for value in values]
    if spec.get("together"):
        return [flag, *values]
    return [word for value in values for word in (flag, value)]


def check_args(command: Any, args: Any) -> dict[str, list[str]]:
    """Checks all values and gives the words of each param that has any."""
    if not isinstance(args, dict):
        raise CommandInputError("args must be a JSON object.")
    params = _part(command, "params")
    known = {name for name, spec in params.items() if "derive" not in spec}
    unknown = sorted(str(name) for name in args if name not in known)
    if unknown:
        raise CommandInputError(f"Unknown args: {', '.join(unknown)[:300]}.")
    words: dict[str, list[str]] = {}
    texts: dict[str, str] = {}
    for name, spec in params.items():
        if name not in known:
            continue
        label = f"args.{name}"
        value = args.get(name)
        if value is None:
            if spec.get("optional"):
                continue
            if "default" not in spec:
                if "switch" in spec:
                    continue
                raise CommandInputError(f"{label} is required.")
            value = spec["default"]
        if "switch" in spec:
            if spec["type"] == "boolean":
                count = int(_value(label, {"type": "boolean"}, value) == "true")
            else:
                count = _whole(value, label, 0, int(min(spec.get("max", 10), 100)))
            words[name] = [spec["switch"]] * count
            continue
        values = [_value(label, spec, item) for item in _items(label, spec, value)]
        if len(values) == 1:
            texts[name] = values[0]
        words[name] = _flagged(spec, values)
    for name, spec in params.items():
        if "derive" in spec and spec["derive"]["from"] in texts:
            text = str(spec["derive"]["format"]).replace("{value}", texts[spec["derive"]["from"]])
            if "\x00" in text or (text.startswith("-") and not _joined(spec)):
                raise CommandInputError(f"args.{spec['derive']['from']} is not usable here.")
            words[name] = _flagged(spec, [text])
    return words


def form_fields(command: Any) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """One plain form field for every value of a command, and the names of those that are needed."""
    fields: dict[str, dict[str, Any]] = {}
    needed: list[str] = []
    for name, spec in _part(command, "params").items():
        if "derive" in spec:
            continue
        item: dict[str, Any] = {"type": "string" if spec["type"] == "enum" else spec["type"]}
        notes = [str(spec.get("description") or "").strip()]
        if spec.get("repeat"):
            # A form has no lists, so the items stand below each other in one text.
            item = {"type": "string"}
            notes += ["One item per line.", f"Allowed: {', '.join(spec['enum'][:30])}." if "enum" in spec else ""]
        else:
            for ours, theirs in (("enum", "enum"), ("min", "minimum"), ("max", "maximum"), ("min_length", "minLength"),
                                 ("max_length", "maxLength"), ("default", "default")):
                if ours in spec:
                    item[theirs] = spec[ours]
            if spec.get("pattern"):
                item["pattern"] = f"^(?:{spec['pattern']})$"
        if text := " ".join(note for note in notes if note):
            item["description"] = text
        fields[name] = item
        if not spec.get("optional") and "default" not in spec and "switch" not in spec:
            needed.append(name)
    return fields, needed


def args_from_fields(command: Any, fields: dict[str, str]) -> dict[str, Any]:
    """The values of a command from the texts of a form. An empty field counts as not given.

    ``args`` with all values as one JSON text also works, for programs that call a command themselves.
    """
    params = _part(command, "params")
    if "args" in fields and "args" not in params:
        if len(fields) > 1:
            raise CommandInputError("Send either args or one field for each value.")
        try:
            return json.loads(fields["args"] or "{}")
        except ValueError:
            raise CommandInputError("args is not valid JSON.") from None
    args: dict[str, Any] = {}
    for name, text in fields.items():
        spec = params.get(name)
        if spec is None or "derive" in spec:
            raise CommandInputError(f"{name[:80]} is not a value or a file of this command.")
        if text.strip() == "":
            continue
        if spec.get("repeat"):
            args[name] = [_from_text(name, spec, line.strip()) for line in text.splitlines() if line.strip()]
        else:
            args[name] = _from_text(name, spec, text)
    return args


def _from_text(name: str, spec: dict[str, Any], text: str) -> Any:
    kind, plain = spec["type"], text.strip()
    if kind == "boolean":
        if plain.lower() not in {"true", "false"}:
            raise CommandInputError(f"{name} must be true or false.")
        return plain.lower() == "true"
    if kind in {"integer", "number"}:
        try:
            value = float(plain)
            return int(plain) if re.fullmatch(r"[+-]?[0-9]{1,30}", plain) else int(value) if kind == "integer" and value.is_integer() else value
        except (ValueError, OverflowError):
            raise CommandInputError(f"{name} must be a number.") from None
    return text


def input_fields(command: Any) -> dict[str, str]:
    """Upload fields and the input each one belongs to. A repeated input has the fields name, name_2 to name_8."""
    inputs = _part(command, "inputs")
    fields = {name: name for name in inputs}
    for name, spec in inputs.items():
        if spec.get("repeat"):
            for number in range(2, min(int(spec.get("max_items", 8)), 8) + 1):
                fields.setdefault(f"{name}_{number}", name)
    return fields


def group_inputs(command: Any, paths: dict[str, str]) -> dict[str, Any]:
    """Turns ``{"file": a, "file_2": b}`` into ``{"file": [a, b]}``, the form that ``build_words`` takes."""
    inputs, fields = _part(command, "inputs"), input_fields(command)
    unknown = sorted(str(name) for name in paths if name not in fields)
    if unknown:
        raise CommandInputError(f"Unknown inputs: {', '.join(unknown)[:300]}.")

    def order(field: str) -> tuple[str, int]:
        match = _NUMBERED.fullmatch(field) if fields[field] != field else None
        return fields[field], int(match.group(2)) if match else 1

    grouped: dict[str, Any] = {}
    for field in sorted(paths, key=order):
        name = fields[field]
        if inputs[name].get("repeat"):
            grouped.setdefault(name, []).append(paths[field])
        else:
            grouped[name] = paths[field]
    return grouped


def check_input_file(command: Any, field: str, filename: str, size: int) -> str:
    """Checks an uploaded file and gives its ending. The name itself is never used as a path."""
    name = input_fields(command).get(field)
    if name is None:
        raise CommandInputError(f"Unknown input: {field}.")
    spec = _part(command, "inputs")[name]
    if not isinstance(filename, str) or not filename or filename.startswith(".") or re.search(r"[\x00-\x1f/\\:]", filename):
        raise CommandInputError(f"The file for {field} needs a plain file name.")
    if size > int(spec.get("max_bytes", MAX_INPUT_BYTES)):
        raise CommandInputError(f"The file for {field} is larger than {int(spec.get('max_bytes', MAX_INPUT_BYTES))} bytes.")
    ending = "." + filename.rsplit(".", 1)[1].lower() if "." in filename else ""
    _check_ending(field, spec, ending)
    return ending if _EXTENSION.fullmatch(ending) else ""


def _check_ending(name: str, spec: dict[str, Any], ending: str) -> None:
    allowed = [str(item).lower() for item in spec.get("extensions", ["*"])]
    if "*" not in allowed and ending.lower() not in allowed:
        raise CommandInputError(f"The file for {name} must end with {', '.join(allowed[:30])}.")


def output_name(command: Any, args: Any) -> str:
    """Name of the output file or folder inside the job folder."""
    outputs = _part(command, "outputs")
    source = outputs.get("name_from")
    chosen = args.get(source) if source and isinstance(args, dict) else None
    if chosen is not None:
        return _output_file_name(chosen, f"args.{source}")
    if outputs.get("name"):
        return _output_file_name(outputs["name"], "outputs.name")
    ending = re.search(r"\.[A-Za-z0-9]{1,12}$", str(outputs.get("glob") or ""))
    return "output" + (ending.group(0) if ending else "")


def stdin_input(command: Any) -> str:
    """Name of the input that the program reads as standard input, or an empty text."""
    return next((name for name, spec in _part(command, "inputs").items() if spec.get("stdin")), "")


def _input_words(command: Any, input_paths: Any) -> dict[str, list[str]]:
    inputs = _part(command, "inputs")
    if not isinstance(input_paths, dict):
        raise CommandInputError("Input files must be an object.")
    unknown = sorted(str(name) for name in input_paths if name not in inputs)
    if unknown:
        raise CommandInputError(f"Unknown inputs: {', '.join(unknown)[:300]}.")
    words: dict[str, list[str]] = {}
    for name, spec in inputs.items():
        value = input_paths.get(name)
        if value is None or (spec.get("repeat") and value == []):
            if spec.get("required", True):
                raise CommandInputError(f"The file {name} is required.")
            continue
        if spec.get("repeat") and isinstance(value, str):
            value = [value]
        paths = _items(f"The file {name}", spec, value)
        for path in paths:
            if not isinstance(path, str) or not path or "\x00" in path or path.startswith("-") or len(path) > 4096:
                raise CommandInputError(f"The path of {name} is not usable.")
            base = path.replace("\\", "/").rsplit("/", 1)[-1]
            _check_ending(name, spec, "." + base.rsplit(".", 1)[1] if "." in base else "")
        words[name] = [] if spec.get("stdin") else _flagged(spec, paths)
    return words


def build_words(command: Any, args: dict[str, Any], input_paths: dict[str, Any], output_path: str) -> list[str]:
    """The words after the program itself. Raises ``CommandInputError`` when anything does not fit."""
    check_command(command)
    argv, params, inputs, outputs = (_part(command, name) for name in ("argv", "params", "inputs", "outputs"))
    output_name(command, args)
    given = {**_input_words(command, input_paths), **check_args(command, args)}
    given.pop(outputs.get("name_from"), None)
    placed = {match.group(1) for word in argv if (match := _PLACEHOLDER.fullmatch(word))}
    options = [
        word for specs in (inputs, params) for name, spec in specs.items()
        if name not in placed and (spec.get("flag") or spec.get("switch")) for word in given.get(name, [])
    ]
    words: list[str] = []
    for word in argv:
        match = _PLACEHOLDER.fullmatch(word)
        if not match:
            words.append(word)
        elif match.group(1) == "options":
            words.extend(options)
        elif match.group(1) == "output":
            if not isinstance(output_path, str) or not output_path or "\x00" in output_path or output_path.startswith("-"):
                raise CommandInputError("The path of the output is not usable.")
            words.extend(_flagged(outputs, [output_path]))
        else:
            words.extend(given.get(match.group(1), []))
    if "options" not in placed:
        words.extend(options)
    if len(words) > MAX_WORDS or sum(map(len, words)) > MAX_TOTAL_CHARS:
        raise CommandInputError("The values are too long together.")
    return words


__all__ = [
    "CommandInputError", "build_words", "check_args", "check_command", "check_input_file", "group_inputs",
    "input_fields", "output_name", "stdin_input",
]
