"""Calls one function of this project from the command line. Added by Lynewright; the project stays as it is.

    python lynewright_functions.py NAME --lynewright-output FOLDER --width=80 --tag=a --tag=b

The functions that may be called, and the kinds of their values, stand in lynewright_functions.json. No
other function can be reached. ``--lynewright-json`` takes all values as one JSON object, or as the
name of a file with that object after an @. The result is written to FOLDER/result.json. Only the
standard library is used, from Python 3.8 on.
"""
import asyncio
import dataclasses
import importlib
import inspect
import json
import os
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
MAX_ITEMS = 10000


class WrongValue(Exception):
    pass


def convert(name, spec, value, module, folder):
    """Turns a text from the command line, or a value from JSON, into what the function expects."""
    kind = spec["type"]
    if value is None:
        return None
    if kind == "input_file":
        path = Path(str(value))
        if not path.is_file():
            raise WrongValue("%s: the file is missing." % name)
        return path if spec.get("path") else str(path)
    if kind in ("output_file", "output_folder"):
        plain = os.path.basename(str(value).replace("\\", "/"))
        if not plain or plain != str(value) or plain in (".", ".."):
            raise WrongValue("%s must be a plain name." % name)
        path = folder / plain
        if kind == "output_folder":
            path.mkdir(exist_ok=True)
        return path if spec.get("path") else str(path)
    try:
        if kind == "integer":
            if isinstance(value, bool) or (isinstance(value, float) and value != int(value)):
                raise ValueError
            return int(value)
        if kind == "number":
            return float(value)
        if kind == "boolean":
            if isinstance(value, bool):
                return value
            return {"true": True, "false": False}[str(value).lower()]
        if kind == "string":
            return str(value)
        if kind == "choice":
            for choice in spec["choices"]:
                if value == choice or str(value) == str(choice):
                    return getattr(module, spec["class"])(choice) if spec.get("class") else choice
            raise ValueError
        value = json.loads(value) if isinstance(value, str) else value
        if kind == "object" and not isinstance(value, dict) or kind == "list" and not isinstance(value, list):
            raise ValueError
        if spec.get("class"):
            return getattr(module, spec["class"])(**value)
        return value
    except (ValueError, KeyError, TypeError) as exc:
        raise WrongValue("%s is not a valid %s." % (name, kind)) from exc


def collect(sequence, spec):
    return {"tuple": tuple, "set": set}.get(spec.get("as"), list)(sequence)


def plain(value, folder, depth=0):
    """The result as JSON data. Files that the function names are copied to the output folder."""
    if depth > 20:
        return str(value)
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if value == value and value not in (float("inf"), float("-inf")) else None
    if isinstance(value, (bytes, bytearray)):
        target = folder / "result.bin"
        target.write_bytes(bytes(value))
        return {"file": target.name}
    if isinstance(value, Path):
        if value.is_file():
            target = folder / value.name
            if value.resolve() != target.resolve():
                shutil.copyfile(str(value), str(target))
            return {"file": target.name}
        return str(value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {item.name: plain(getattr(value, item.name), folder, depth + 1) for item in dataclasses.fields(value)}
    if isinstance(value, dict):
        return {str(key): plain(item, folder, depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [plain(item, folder, depth + 1) for item in value]
    for method in ("model_dump", "tolist", "to_dict", "isoformat"):
        if callable(getattr(value, method, None)):
            return plain(getattr(value, method)(), folder, depth + 1)
    if inspect.isgenerator(value) or hasattr(value, "__next__"):
        items = []
        for item in value:
            if len(items) >= MAX_ITEMS:
                break
            items.append(plain(item, folder, depth + 1))
        return items
    if hasattr(value, "value") and type(value).__mro__[-2].__name__ == "Enum":
        return value.value
    return str(value)


def read_words(words):
    folder, given = None, {}
    position = 0
    while position < len(words):
        word = words[position]
        if word == "--lynewright-output" and position + 1 < len(words):
            folder = Path(words[position + 1])
            position += 2
            continue
        name, separator, value = word.partition("=")
        if not name.startswith("--") or not separator:
            raise WrongValue("Expected --name=value, not %s." % word[:80])
        if name == "--lynewright-json":
            text = Path(value[1:]).read_text(encoding="utf-8") if value.startswith("@") else value
            values = json.loads(text)
            if not isinstance(values, dict):
                raise WrongValue("The values must be a JSON object.")
            given.update(values)
        else:
            given.setdefault(name[2:], []).append(value)
        position += 1
    return folder or Path("output"), given


def main(words):
    functions = json.loads((HERE / "lynewright_functions.json").read_text(encoding="utf-8"))["functions"]
    if not words or words[0] in ("-h", "--help") or words[0] not in functions:
        print("usage: lynewright_functions.py NAME [--name=value ...]\n\nCommands:")
        for name, function in functions.items():
            print("  %-24s %s" % (name, function.get("description", "").split("\n")[0]))
        return 0 if words and words[0] in ("-h", "--help") else 2
    function = functions[words[0]]
    folder, given = read_words(words[1:])
    unknown = set(given) - set(function["params"])
    if unknown:
        raise WrongValue("Unknown values: %s." % ", ".join(sorted(unknown)))
    folder.mkdir(parents=True, exist_ok=True)
    folder = folder.resolve()
    for place in reversed(function.get("paths", [""])):
        sys.path.insert(0, str(HERE / place))
    module = importlib.import_module(function["module"])
    target = getattr(module, function["name"])
    positional, named = [], {}
    for name, spec in function["params"].items():
        if name not in given:
            if spec.get("required"):
                raise WrongValue("%s is missing." % name)
            continue
        value = given[name]
        if spec.get("repeat"):
            value = value if isinstance(value, list) else [value]
            value = collect([convert(name, spec, item, module, folder) for item in value], spec)
        else:
            if isinstance(value, list) and spec["type"] != "list":
                value = value[-1]
            elif isinstance(value, list) and len(value) == 1 and isinstance(value[0], str):
                value = value[0]
            value = convert(name, spec, value, module, folder)
        if spec.get("positional"):
            positional.append(value)
        else:
            named[name] = value
    result = target(*positional, **named)
    if inspect.isawaitable(result):
        async def wait():
            return await result
        result = asyncio.run(wait())
    text = json.dumps({"result": plain(result, folder)}, ensure_ascii=False, indent=2)
    (folder / "result.json").write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except WrongValue as problem:
        print(problem, file=sys.stderr)
        sys.exit(2)
    except Exception as problem:  # the person sees the reason, not a long trace
        print("%s: %s" % (type(problem).__name__, problem), file=sys.stderr)
        sys.exit(1)
