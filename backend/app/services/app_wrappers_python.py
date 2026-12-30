# SPDX-License-Identifier: AGPL-3.0-or-later
"""Makes the public functions of a Python library callable, without running any of its code here.

The source is only parsed. For the chosen functions one small program is added
(app/resources/app_functions/lynewright_functions.py) with a list of what it may call.
"""
from __future__ import annotations

import ast
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any

from execution_contracts.apps import AppCommand

from app.services.app_command_words import RESERVED
from app.services.app_wrappers_commands import DEFAULT_INPUT_BYTES, DEFAULT_LIMITS, FILE_NAME_PATTERN, value_direction

RUNNER = "lynewright_functions.py"
LIST = "lynewright_functions.json"
_RESOURCE = Path(__file__).resolve().parents[1] / "resources" / "app_functions" / RUNNER
MAX_FILES = 2000
MAX_FILE_BYTES = 1_000_000
MAX_FUNCTIONS = 300
MAX_PARAMS, MAX_CHOICES, MAX_NOTE_CHARS = 200, 500, 20_000
_SKIPPED_FOLDERS = {
    "test", "tests", "testing", "docs", "doc", "examples", "example", "benchmarks", "build", "dist", "node_modules", "venv", ".venv", "env", "site-packages",
    "migrations", "vendor", "_vendor", "scripts",
}
_SKIPPED_FILES = {"setup.py", "conftest.py", "noxfile.py", "tasks.py", "fabfile.py", "manage.py", RUNNER}
_CHANGED_BY = {
    "overload", "contextmanager", "asynccontextmanager", "property", "fixture", "command", "group", "callback", "route", "get", "post", "put", "patch",
    "delete", "websocket", "task", "shared_task", "errorhandler", "middleware", "on_event", "event", "step", "given", "when", "then", "hookimpl", "singledispatch",
}
_PLAIN = {"int": "integer", "float": "number", "str": "string", "bool": "boolean", "complex": "", "Decimal": "", "bytes": ""}
_LISTS = {"list": "", "List": "", "Sequence": "", "Iterable": "", "Collection": "", "MutableSequence": "", "tuple": "tuple", "Tuple": "tuple", "set": "set", "Set": "set", "frozenset": "set"}
_OBJECTS = {"dict", "Dict", "Mapping", "MutableMapping", "TypedDict"}
_PATHS = {"Path", "PurePath", "PosixPath", "PathLike", "FilePath", "StrPath"}


@dataclass(frozen=True)
class FunctionParam:
    name: str
    type: str                   # integer, number, string, boolean, choice, object, list, input_file, output_file, output_folder
    required: bool = True
    repeat: bool = False        # a list of such values
    default: Any = None
    description: str = ""
    choices: tuple[Any, ...] = ()
    class_name: str = ""        # a dataclass or an Enum of the same file
    collection: str = ""        # tuple or set instead of list
    path: bool = False          # wants a pathlib.Path, not a text
    positional: bool = False


@dataclass(frozen=True)
class FunctionInfo:
    id: str                     # module.function, or package.function when the package offers it itself
    file: str
    module: str
    name: str
    description: str = ""
    params: tuple[FunctionParam, ...] = ()
    returns: str = ""
    import_folder: str = ""
    problem: str = ""           # why it cannot be called from outside; empty when it can
    left_out: tuple[str, ...] = field(default=())


def python_functions(files: dict[str, bytes]) -> list[FunctionInfo]:
    """``find_functions`` in the second process of ``app_reading``, because the files come from strangers."""
    from app.services import app_reading

    values = app_reading.read("functions", files={name: body for name, body in files.items() if name.endswith(".py")})
    return [FunctionInfo(**{**value, "params": tuple(FunctionParam(**{**param, "choices": tuple(param["choices"])}) for param in value["params"]),
                            "left_out": tuple(value["left_out"])}) for value in values]


def find_functions(files: dict[str, bytes]) -> list[FunctionInfo]:
    """Public functions with type hints. Nothing is imported or run."""
    found: list[FunctionInfo] = []
    names = set(files)
    offered = _offered_by_packages(files)
    sources = {source for source, _ in offered}
    for path in sorted(names)[:MAX_FILES * 5]:
        parts = PurePosixPath(path).parts
        if not path.endswith(".py") or len(files[path]) > MAX_FILE_BYTES or parts[-1] in _SKIPPED_FILES or parts[-1].startswith("test_") \
                or {part.lower() for part in parts[:-1]} & _SKIPPED_FOLDERS:
            continue
        module, folder = _module_name(path, names)
        private = any(part.startswith("_") for part in module.split("."))
        if not module or (private and module not in sources):
            continue
        try:
            tree = ast.parse(files[path])
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            continue
        listed = None if private else _listed_names(tree)
        classes = _classes(tree)
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.name.startswith("_") or (listed is not None and node.name not in listed):
                continue
            if any(_last_name(item) in _CHANGED_BY for item in node.decorator_list):
                continue
            public = offered.get((module, node.name))
            if private and public is None:
                continue
            try:
                info = _function(node, path, module, folder, classes)
            except RecursionError:
                continue
            if info is not None:
                found.append(replace(info, id=public) if public else info)
        if len(found) >= MAX_FUNCTIONS:
            break
    return found[:MAX_FUNCTIONS]


def _module_name(path: str, names: set[str]) -> tuple[str, str]:
    """The module and the folder that must be on the import path."""
    file = PurePosixPath(path)
    parts = [file.stem] if file.stem != "__init__" else []
    folder = file.parent
    while str(folder) != "." and str(folder / "__init__.py") in names:
        parts.insert(0, folder.name)
        folder = folder.parent
    place = "" if str(folder) == "." else str(folder)
    if any(not part.isidentifier() for part in parts):
        return "", place
    return ".".join(parts), place


def _offered_by_packages(files: dict[str, bytes]) -> dict[tuple[str, str], str]:
    """Functions that ``__init__.py`` takes from its own modules, often private ones, with their public names."""
    offered: dict[tuple[str, str], str] = {}
    names = set(files)
    for path in sorted(files):
        if PurePosixPath(path).name != "__init__.py" or len(files[path]) > MAX_FILE_BYTES:
            continue
        package, _ = _module_name(path, names)
        if not package or any(part.startswith("_") for part in package.split(".")):
            continue
        try:
            tree = ast.parse(files[path])
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            continue
        for node in tree.body:
            if not isinstance(node, ast.ImportFrom) or not node.module:
                continue
            source = f"{package}.{node.module}" if node.level == 1 else node.module if node.level == 0 and node.module.startswith(package + ".") else ""
            for item in node.names if source else []:
                name = item.asname or item.name
                if not name.startswith("_"):
                    offered.setdefault((source, item.name), f"{package}.{name}")
    return offered


def _listed_names(tree: ast.Module) -> set[str] | None:
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(item, ast.Name) and item.id == "__all__" for item in node.targets):
            if isinstance(node.value, (ast.List, ast.Tuple)):
                return {item.value for item in node.value.elts if isinstance(item, ast.Constant) and isinstance(item.value, str)}
    return None


def _classes(tree: ast.Module) -> dict[str, Any]:
    """Dataclasses, and Enums with their values, that can be built from JSON."""
    known: dict[str, Any] = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        if any(_last_name(item) == "dataclass" for item in node.decorator_list):
            known[node.name] = "dataclass"
        elif any(_last_name(item) in {"Enum", "StrEnum", "IntEnum"} for item in node.bases):
            values = [item.value.value for item in node.body if isinstance(item, ast.Assign) and isinstance(item.value, ast.Constant) and isinstance(item.value.value, (str, int))]
            if 0 < len(values) <= MAX_CHOICES:
                known[node.name] = tuple(values)
    return known


def _last_name(node: ast.AST) -> str:
    if isinstance(node, ast.Call):
        node = node.func
    return node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else ""


def _function(node: ast.FunctionDef | ast.AsyncFunctionDef, path: str, module: str, folder: str, classes: dict[str, Any]) -> FunctionInfo | None:
    about, notes = _docstring(ast.get_docstring(node) or "")
    arguments = [*node.args.posonlyargs, *node.args.args]
    defaults: list[ast.expr | None] = [None] * (len(arguments) - len(node.args.defaults)) + list(node.args.defaults)
    pairs = [*zip(arguments, defaults), *zip(node.args.kwonlyargs, node.args.kw_defaults)]
    if len(pairs) > MAX_PARAMS or not any(item.annotation for item, _ in pairs) and node.returns is None:
        return None
    params: list[FunctionParam] = []
    left_out: list[str] = []
    problem = ""
    for item, default in pairs:
        param = _param(item, default, notes.get(item.arg, ""), classes, item in node.args.posonlyargs)
        if param is not None:
            params.append(param)
        elif default is not None:
            left_out.append(item.arg)
        else:
            problem = problem or f"{item.arg} has a type that cannot be given from outside."
    returns = ast.unparse(node.returns)[:200] if node.returns is not None else ""
    return FunctionInfo(f"{module}.{node.name}", path, module, node.name, about, tuple(params), returns, folder, problem, tuple(left_out))


def _docstring(text: str) -> tuple[str, dict[str, str]]:
    """The description, and the notes for params in Google, NumPy or Sphinx style."""
    text = re.sub(r"(?<!\s)\s{100,}", "\n\n", re.sub(r"\n\s*\n", lambda gap: "\n\n" + gap[0].rpartition("\n")[2], text[:MAX_NOTE_CHARS]))
    notes = {name: note.strip() for name, note in re.findall(r"^\s*:param (?:[\w\[\], .|]+ )?(\w+):\s*(.+(?:\n\s{2,}\S.*)*)", text, re.MULTILINE)}
    head = re.split(r"\n\s*(?::param|:return|:raises|(?:Args|Arguments|Parameters|Returns|Raises|Yields|Example|Examples|Notes?)\s*:?\s*\n)", "\n" + text)[0].strip()
    if match := re.search(r"^\s*(?:Args|Arguments|Parameters):\s*\n((?:\s+.*(?:\n|$)|\n)+)", text, re.MULTILINE):
        for name, note in re.findall(r"^\s+\*{0,2}(\w+)(?:\s*\([^)\n]{0,300}\))?:\s*(.+(?:\n\s{8,}\S.*)*)", match.group(1), re.MULTILINE):
            notes.setdefault(name, note)
    if match := re.search(r"^\s*Parameters\s*\n\s*-{3,}\s*\n((?:.*\n?)+?)(?=^\s*\w+\s*\n\s*-{3,}|\Z)", text, re.MULTILINE):
        for name, note in re.findall(r"^\s*(\w+)\s*(?::[^\n]*)?\n((?:\s{4,}\S.*(?:\n|$))+)", match.group(1), re.MULTILINE):
            notes.setdefault(name, note)
    return re.sub(r"\s+", " ", head)[:600], {name: re.sub(r"\s+", " ", note).strip()[:240] for name, note in notes.items()}


def _param(item: ast.arg, default: ast.expr | None, note: str, classes: dict[str, Any], positional: bool) -> FunctionParam | None:
    value = default.value if isinstance(default, ast.Constant) else None
    if item.annotation is None:
        kind = {bool: "boolean", int: "integer", float: "number", str: "string"}.get(type(value))
        found: dict[str, Any] | None = {"type": kind} if kind and default is not None else None
    else:
        found = _type(item.annotation, classes)
    if found is None:
        return None
    if found["type"] in {"path", "string"} and "choices" not in found:
        way = value_direction(item.arg, note)
        if found["type"] == "path":
            found = {**found, "type": {"out": "output_file", "outdir": "output_folder", "indir": ""}.get(way, "input_file")}
            if not found["type"]:
                return None         # a folder cannot be uploaded
        elif way in {"in", "out", "outdir"} and not isinstance(value, str):
            found = {**found, "type": {"in": "input_file", "out": "output_file", "outdir": "output_folder"}[way]}
    if found["type"].startswith("output_") and found.get("repeat"):
        return None
    return FunctionParam(
        item.arg, found["type"], default is None, bool(found.get("repeat")),
        value if isinstance(value, (str, int, float, bool)) else None, note, tuple(found.get("choices", ())), found.get("class", ""),
        found.get("collection", ""), bool(found.get("path")), positional,
    )


def _type(node: ast.expr, classes: dict[str, Any]) -> dict[str, Any] | None:
    """What a type hint means here, or None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        try:
            return _type(ast.parse(node.value, mode="eval").body, classes)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            return None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _one_of([node.left, node.right], classes)
    if isinstance(node, (ast.Name, ast.Attribute)):
        name = _last_name(node)
        if _PLAIN.get(name):
            return {"type": _PLAIN[name]}
        if name in _PATHS:
            return {"type": "path", "path": name != "StrPath"}
        if name in _LISTS:
            return {"type": "list"} if not _LISTS[name] else None
        if name in _OBJECTS:
            return {"type": "object"}
        if name in classes:
            return {"type": "object", "class": name} if classes[name] == "dataclass" else {"type": "choice", "choices": classes[name], "class": name}
        return None
    if not isinstance(node, ast.Subscript):
        return None
    name = _last_name(node.value)
    inner = list(node.slice.elts) if isinstance(node.slice, ast.Tuple) else [node.slice]
    if name == "Annotated":
        return _type(inner[0], classes)
    if name == "Optional":
        return _type(inner[0], classes)
    if name == "Union":
        return _one_of(inner, classes)
    if name == "Literal":
        values = [item.value for item in inner if isinstance(item, ast.Constant) and isinstance(item.value, (str, int))]
        return {"type": "choice", "choices": tuple(values)} if values and len(values) == len(inner) <= MAX_CHOICES else None
    if name in _PATHS:
        return {"type": "path", "path": True}
    if name in _OBJECTS:
        return {"type": "object"}
    if name in _LISTS:
        if name in {"tuple", "Tuple"} and not (len(inner) == 2 and isinstance(inner[1], ast.Constant) and inner[1].value is Ellipsis):
            return None
        part = _type(inner[0], classes)
        if part and part["type"] in {"integer", "number", "string", "boolean", "path", "choice"} and not part.get("repeat"):
            return {**part, "repeat": True, "collection": _LISTS[name]}
        return {"type": "list"} if not _LISTS[name] else None
    return None


def _one_of(nodes: list[ast.expr], classes: dict[str, Any]) -> dict[str, Any] | None:
    """``X | None`` is X; ``str | Path`` is a path; otherwise the first kind that fits."""
    kinds = [_type(item, classes) for item in nodes if not (isinstance(item, ast.Constant) and item.value is None)]
    known = [item for item in kinds if item is not None]
    if not known:
        return None
    for wanted in ("path", "number"):
        for item in known:
            if item["type"] == wanted and not item.get("repeat") and all(other["type"] in {wanted, "string", "integer"} for other in known):
                return {**item, "path": False} if wanted == "path" and any(other["type"] == "string" for other in known) else item
    return known[0]


# ---------------------------------------------------------------- the added program

def function_app_files(
    files: dict[str, bytes], chosen: Sequence[FunctionInfo | str], *, python: str = "python",
) -> tuple[dict[str, bytes], list[AppCommand], list[str]]:
    """Files to add, one command for each chosen function, and how the program is started.

    ``chosen`` holds entries of ``python_functions`` or their ids.
    """
    known = {item.id: item for item in python_functions(files)}
    functions: list[FunctionInfo] = []
    for item in chosen:
        info = known.get(item if isinstance(item, str) else item.id)
        if info is None or info.problem:
            raise ValueError(f"{item if isinstance(item, str) else item.id} cannot be offered. {info.problem if info else 'It was not found.'}")
        functions.append(info)
    if not functions:
        raise ValueError("Choose at least one function.")
    for name in (RUNNER, LIST):
        if name in files and b"lynewright" not in files[name][:400].lower():
            raise ValueError(f"The project already has a file {name}.")
    names = [info.name for info in functions]
    listed: dict[str, Any] = {}
    commands: list[AppCommand] = []
    for info in functions:
        base = info.name if names.count(info.name) == 1 else info.id
        command_id = re.sub(r"[^A-Za-z0-9]+", "_", base).strip("_")[:64]
        listed[command_id] = {
            "module": info.module, "name": info.name, "description": info.description, "paths": [info.import_folder],
            "params": {param.name: _listed_param(param) for param in info.params},
        }
        commands.append(_command(command_id, info))
    text = json.dumps({"added_by": "lynewright", "functions": listed}, ensure_ascii=False, indent=2) + "\n"
    return {RUNNER: _RESOURCE.read_bytes(), LIST: text.encode()}, commands, [python, RUNNER]


def _listed_param(param: FunctionParam) -> dict[str, Any]:
    made = {
        "type": param.type, "required": param.required, "repeat": param.repeat, "choices": list(param.choices), "class": param.class_name,
        "as": param.collection, "path": param.path, "positional": param.positional,
    }
    return {key: value for key, value in made.items() if value or key == "type"}


def _command(command_id: str, info: FunctionInfo) -> AppCommand:
    params: dict[str, dict[str, Any]] = {}
    inputs: dict[str, dict[str, Any]] = {}
    for param in info.params:
        name = param.name.strip("_") or "value"
        name = f"{name}_value" if name in RESERVED or not name[0].isalpha() else name
        name = name[:64] if name.isascii() else f"value_{len(params) + len(inputs) + 1}"
        place: dict[str, Any] = {"flag": f"--{param.name}="}
        if param.repeat:
            place["repeat"] = True
            if param.required:
                place["min_items"] = 1
        if param.description:
            place["description"] = param.description
        if param.type == "input_file":
            inputs[name] = {"extensions": ["*"], "max_bytes": DEFAULT_INPUT_BYTES, "required": param.required, **place}
            continue
        missing = {} if param.required else {"optional": True}
        if param.type in {"output_file", "output_folder"}:
            standard = {"default": "output.txt" if param.type == "output_file" else "files"} if param.required else {}
            note = f"{param.description} A plain name with its ending; the file is among the results.".strip()
            params[name] = {"type": "string", "pattern": FILE_NAME_PATTERN, **place, **standard, **missing, "description": note[:240]}
        elif param.type in {"object", "list"}:
            note = f"{param.description} As JSON text, for example {'{}' if param.type == 'object' else '[1, 2]'}.".strip()
            params[name] = {"type": "string", **place, **missing, "description": note[:240]}
        elif param.type == "choice":
            params[name] = {"type": "enum", "enum": [str(item) for item in param.choices], **place, **missing, **_default(param)}
        else:
            params[name] = {"type": param.type, **place, **missing, **_default(param)}
    about = info.description or f"Calls {info.id}."
    if info.returns and info.returns != "None":
        about += f" Gives {info.returns} in result.json."
    return AppCommand(
        id=command_id, description=about[:1000], argv=[command_id, "--lynewright-output", "{output}", "{options}"] if params or inputs else [command_id, "--lynewright-output", "{output}"],
        params=params, inputs=inputs, outputs={"glob": "output/*", "kind": "folder", "name": "output"}, limits=dict(DEFAULT_LIMITS),
    )


def _default(param: FunctionParam) -> dict[str, Any]:
    if param.default is None or param.repeat:
        return {}
    return {"default": str(param.default) if param.type == "choice" else param.default}


__all__ = ["FunctionInfo", "FunctionParam", "function_app_files", "python_functions"]
