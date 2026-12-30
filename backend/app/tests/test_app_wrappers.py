"""Commands from help texts, their words, and their description as tools."""
from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from app.services import app_command_words as words
from app.tests.test_integration_file import _manager
from app.services.app_wrappers import (
    commands_from_help, function_app_files, integration_file_for_commands, openapi_for_commands, openapi_for_web, python_functions,
)
from execution_contracts.apps import AppCommand

TEXTS = Path(__file__).parent / "fixtures" / "help_texts"
EXPECTED: dict[str, dict[str, Any]] = json.loads((TEXTS / "expected.json").read_text(encoding="utf-8"))
APP_ID = "app_" + "a" * 24
KINDS = {"int": "integer", "num": "number", "bool": "boolean", "str": "string", "enum": "enum"}


def _text(name: str) -> str:
    return (TEXTS / f"{name}.txt").read_text(encoding="utf-8")


def _commands(name: str) -> list[AppCommand]:
    return commands_from_help(EXPECTED[name].get("program", name.split("/")[-1]), _text(name))


def _holds(commands: list[AppCommand], fact: str) -> bool:
    """One line of expected.json, for example ``width int 1..4000 required``."""
    name, _, rest = fact.partition(" ")
    command = commands[0]
    if "." in name:
        prefix, name = name.split(".", 1)
        command = next(item for item in commands if item.id == prefix)
    kind, *notes = rest.split(" ")
    if name == "absent":
        return kind not in command.params and kind not in command.inputs
    if name == "output":
        words_before = [command.outputs["flag"]] if "flag" in command.outputs else command.argv[command.argv.index("{output}") - 1:][:1] if "{output}" in command.argv else [None]
        wanted = notes[0]
        return words_before[0] is not None and (words_before[0] == wanted or wanted == "nothing" and not str(words_before[0]).startswith("-"))
    if kind == "in":
        spec = command.inputs.get(name)
        needed = spec is not None and spec.get("required", True)
    else:
        spec = command.params.get(name)
        if spec is None or spec["type"] != KINDS[kind] and not (spec["type"] == "integer" and kind == "num"):
            return False
        needed = not spec.get("optional")
    if spec is None or needed != ("required" in notes) and "=true" not in notes:
        return False
    for place, note in enumerate(notes):
        if note == "repeat" and not spec.get("repeat"):
            return False
        if note == "count" and spec.get("min_items") != int(notes[place + 1]):
            return False
        if note.startswith(".") and note not in spec["extensions"]:
            return False
        if note.startswith("=") and str(spec.get("default")).lower() != note[1:].lower():
            return False
        if kind == "enum" and place == 0 and spec["enum"] != note.split("|"):
            return False
        if ".." in note and [spec.get("min"), spec.get("max")] != [float(item) for item in note.split("..")]:
            return False
    return "repeat" in notes or "count" in notes or not spec.get("repeat")


# ---------------------------------------------------------------- reading help texts

@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_every_text_gives_safe_commands(name):
    commands = _commands(name)
    assert commands
    assert len({item.id for item in commands}) == len(commands)
    for command in commands:
        words.check_command(command)
        assert all("{" not in word or re.fullmatch(r"\{[A-Za-z]\w*\}", word) for word in command.argv)
        flags = " ".join(str(spec.get("flag") or spec.get("switch") or "") for spec in [*command.params.values(), *command.inputs.values()])
        assert not re.search(r"--(?:help|version|watch|completion)\b(?!-)", flags)
    for line in EXPECTED[name].get("commands", []):
        wanted, state = line.split(" ")
        found = next((item for item in commands if item.id == wanted), None)
        assert found is not None, wanted
        assert found.enabled == (state == "on"), wanted
        assert found.enabled or found.description.startswith("Switched off: ")


def test_facts_of_the_texts():
    """The facts were written down from the texts by hand. ``pytest -s`` shows the rate and what is wrong."""
    missed = []
    total = 0
    for name, entry in EXPECTED.items():
        commands = _commands(name)
        for fact in entry["facts"]:
            total += 1
            if not _holds(commands, fact):
                missed.append(f"{name}: {fact}")
    print(f"\n{total - len(missed)} of {total} facts\n" + "\n".join(missed))
    assert len(missed) <= total * 0.03, missed


def test_subcommands_are_asked_for_and_bounded():
    pages = {
        (): _text("written/click_group"),
        ("add",): "Usage: tool add [OPTIONS] TEXT\n\n  Add a note.\n\nOptions:\n  --tag TEXT  A tag.\n",
        ("export",): "Usage: tool export [OPTIONS] OUTPUT_FILE\n\n  Write all notes to a file.\n\nOptions:\n  --all  Everything.\n",
    }
    asked = []

    def more(given: list[str]) -> str:
        asked.append(given)
        return pages.get(tuple(given[:-1]), "")

    commands = {item.id: item for item in commands_from_help("tool", pages[()], more=more)}
    assert [item for item in asked if item[-1] == "--help"] == [["add", "--help"], ["export", "--help"]]    # serve and update are not even asked
    assert commands["add"].enabled and commands["add"].argv[0] == "add" and commands["add"].params["tag"]["flag"] == "--tag"
    assert commands["export"].argv == ["export", "{options}", "{output}"]
    assert not commands["serve"].enabled and not commands["update"].enabled

    endless = lambda given: "Usage: x [command]\n\nAvailable Commands:\n" + "".join(f"  c{number}{len(given)}  Do it {given}\n" for number in range(40))
    calls = []
    many = commands_from_help("x", endless([]), more=lambda given: (calls.append(given), endless(given))[1])
    assert len(many) <= 64 and len(calls) <= 96


def test_a_failing_question_or_strange_text_never_stops():
    def broken(_given):
        raise RuntimeError("no such command")

    assert all(not item.enabled for item in commands_from_help("tool", _text("written/click_group"), more=broken))
    for text in ("", "\x00\x1b[31m" * 50, "usage: " + "[" * 5000, "-" * 20_000, "Usage: a {b}{c} <<<>>> ... | ||", "Options:\n" + "  --a" * 3000):
        assert commands_from_help("tool", text)
    general = commands_from_help("tool", "")[0]
    assert not general.enabled and general.argv == ["{words}"]
    assert words.build_words(general, {"words": ["--size", "3"]}, {}, "out") == ["--size", "3"]


def test_secrets_and_servers_are_not_offered():
    text = "usage: send [-h] [--token TOKEN] [--password PW] [--size N] file\n\noptions:\n  --token TOKEN  access token\n  --password PW  your password\n  --size N  number of parts\n"
    command = commands_from_help("send", text)[0]
    assert set(command.params) == {"size"} and "--token" in command.description and "--password" in command.description
    assert "port" in _commands("real/uvicorn")[0].params and not _commands("real/uvicorn")[0].enabled


# ---------------------------------------------------------------- better words with AI

def test_ai_can_improve_words_but_not_invent():
    text = _text("written/click")
    seen = {}

    def ask(instructions, data):
        seen.update(data)
        assert "data" in instructions
        return {"commands": [
            {"id": "convert", "description": "Turns a table into another format.", "params": {
                "rows": {"name": "row_count", "description": "How many rows."}, "ratio": {"name": "input_file"}, "column": {"name": "options"},
                "invented": {"name": "x", "flag": "--exec"}, "verbose": {"flag": "--exec", "switch": "--exec", "type": "string"},
                "size": {"type": "enum", "enum": ["not-in-text", "neither"]},
            }},
            {"id": "other", "argv": ["--exec"]},
        ], "argv": ["rm"]}

    plain = commands_from_help("convert", text)[0]
    better = commands_from_help("convert", text, ask=ask)
    assert len(better) == 1 and seen["commands"][0]["id"] == "convert"
    better = better[0]
    assert better.description.startswith("Turns a table") and better.params["row_count"]["flag"] == "--rows"
    assert better.params["row_count"]["max"] == 5000 and {"ratio", "column"} <= set(better.params)
    flags = lambda command: sorted(str(spec.get("flag") or spec.get("switch")) for spec in command.params.values())
    assert flags(better) == flags(plain) and "--exec" not in better.model_dump_json()
    assert better.params["size"]["type"] == plain.params["size"]["type"] and better.argv == plain.argv
    for answer in (None, [], {"commands": "no"}, {"commands": [{"id": "convert", "params": []}]}):
        assert commands_from_help("convert", text, ask=lambda *_: answer) == [plain]
    assert commands_from_help("convert", text, ask=lambda *_: 1 / 0) == [plain]


def test_ai_cannot_switch_a_command_on():
    text = _text("written/click_group")
    ask = lambda *_: {"commands": [{"id": "serve", "enabled": True, "description": "Fine."}]}
    serve = next(item for item in commands_from_help("tool", text, ask=ask) if item.id == "serve")
    assert not serve.enabled and serve.description.startswith("Switched off: ") and "Fine." in serve.description


# ---------------------------------------------------------------- the words

COMMAND = {
    "id": "make", "argv": ["{options}", "-o", "{output}", "{source}", "{extra}"],
    "params": {
        "width": {"type": "integer", "min": 1, "max": 100, "flag": "--width"}, "kind": {"type": "enum", "enum": ["a", "b"], "flag": "--kind=", "optional": True},
        "fast": {"type": "boolean", "switch": "--fast", "optional": True}, "more": {"type": "integer", "min": 0, "max": 3, "switch": "-v", "optional": True},
        "tag": {"type": "string", "flag": "-t", "repeat": True, "optional": True}, "size": {"type": "integer", "flag": "-s", "repeat": True, "together": True, "min_items": 2, "max_items": 2, "optional": True},
        "level": {"type": "integer", "flag": "-O", "joined": True, "optional": True}, "extra": {"type": "string", "repeat": True, "optional": True},
        "ratio": {"type": "number", "flag": "-r", "optional": True},
    },
    "inputs": {"source": {"extensions": [".txt"], "max_bytes": 10}}, "outputs": {"name": "out.bin", "glob": "*"},
}


def _build(args: Any, inputs: Any = None, output: str = "/job/out.bin") -> list[str]:
    return words.build_words(COMMAND, args, {"source": "/job/a.txt"} if inputs is None else inputs, output)


def test_every_value_is_a_field_of_a_form():
    fields, needed = words.form_fields(COMMAND)
    assert needed == ["width"] and set(fields) == set(COMMAND["params"])
    assert fields["width"] == {"type": "integer", "minimum": 1, "maximum": 100} and fields["kind"] == {"type": "string", "enum": ["a", "b"]}
    assert fields["fast"] == {"type": "boolean"} and fields["tag"] == {"type": "string", "description": "One item per line."}
    given = {"width": "3", "kind": "b", "fast": "true", "more": "2", "tag": "p\nq r\n", "size": "4\r\n5", "level": "", "ratio": "0.5"}
    args = words.args_from_fields(COMMAND, given)
    assert args == {"width": 3, "kind": "b", "fast": True, "more": 2, "tag": ["p", "q r"], "size": [4, 5], "ratio": 0.5}
    assert _build(args)[:3] == ["--width", "3", "--kind=b"]
    assert words.args_from_fields(COMMAND, {"args": '{"width": 3}'}) == {"width": 3}
    for wrong in ({"width": "three"}, {"fast": "maybe"}, {"unknown": "1"}, {"args": "{"}, {"args": "{}", "width": "3"}):
        with pytest.raises(words.CommandInputError):
            words.args_from_fields(COMMAND, wrong)


def test_words_come_in_a_fixed_order_and_nothing_extra():
    assert _build({"width": 3}) == ["--width", "3", "-o", "/job/out.bin", "/job/a.txt"]
    assert _build({"extra": ["x", "y"], "level": 2, "size": [4, 5], "tag": ["p", "q r"], "more": 2, "fast": True, "kind": "b", "width": 3}) == [
        "--width", "3", "--kind=b", "--fast", "-v", "-v", "-t", "p", "-t", "q r", "-s", "4", "5", "-O2", "-o", "/job/out.bin", "/job/a.txt", "x", "y",
    ]
    assert _build({"width": 3, "fast": False, "more": 0, "tag": []}) == _build({"width": 3})
    assert _build({"width": 3, "extra": ["$(id); `id` && x"]})[-1] == "$(id); `id` && x"    # one word; there is no shell


@pytest.mark.parametrize("args", [
    {}, {"width": 0}, {"width": 101}, {"width": "3"}, {"width": True}, {"width": 3.5}, {"width": 3, "kind": "c"}, {"width": 3, "fast": "yes"}, {"width": 3, "more": 4},
    {"width": 3, "tag": "p"}, {"width": 3, "tag": ["--evil"]}, {"width": 3, "extra": ["-rf"]}, {"width": 3, "extra": ["a\x00b"]}, {"width": 3, "size": [1]},
    {"width": 3, "unknown": 1}, {"width": 3, "ratio": float("nan")}, {"width": 3, "tag": ["x"] * 101}, [], None,
])
def test_wrong_values_are_refused(args):
    with pytest.raises(words.CommandInputError):
        _build(args)


def test_files_are_checked():
    for inputs in ({}, {"source": "/job/a.exe"}, {"source": "-a.txt"}, {"source": "/job/a.txt", "other": "/x"}, {"source": ["/job/a.txt", "/job/b.txt"]}):
        with pytest.raises(words.CommandInputError):
            _build({"width": 3}, inputs)
    assert words.check_input_file(COMMAND, "source", "A.TXT", 3) == ".txt"
    for name, size in (("a.txt", 11), ("a.exe", 1), ("../a.txt", 1), (".txt", 1), ("a\x00.txt", 1)):
        with pytest.raises(words.CommandInputError):
            words.check_input_file(COMMAND, "source", name, size)


@pytest.mark.parametrize("change", [
    {"argv": ["--x={width}", "{source}"]}, {"argv": ["{nothing}"]}, {"argv": ["{source}", "{source}"]}, {"params": {"options": {"type": "string", "flag": "-x"}}},
    {"params": {"a": {"type": "string"}}}, {"params": {"a": {"type": "shell", "flag": "-x"}}}, {"params": {"a": {"type": "string", "switch": "-x"}}}, {"params": {"a": {"type": "enum", "flag": "-x"}}},
])
def test_wrong_commands_are_refused(change):
    with pytest.raises(words.CommandInputError):
        words.check_command({**COMMAND, **change})


def test_the_name_of_the_result_can_be_chosen_but_not_its_place():
    command = {"id": "x", "argv": ["{output}"], "params": {"name": {"type": "string", "optional": True}}, "outputs": {"name": "a.png", "name_from": "name", "glob": "*"}}
    assert words.output_name(command, {}) == "a.png" and words.output_name(command, {"name": "b.svg"}) == "b.svg"
    assert words.build_words(command, {"name": "b.svg"}, {}, "/job/b.svg") == ["/job/b.svg"]
    for name in ("../a", "/etc/x", "a/b", "-x", ".."):
        with pytest.raises(words.CommandInputError):
            words.output_name(command, {"name": name})


def test_the_words_file_needs_only_the_standard_library():
    source = Path(words.__file__).read_text(encoding="utf-8")
    names = {
        (item.module or "").split(".")[0] if isinstance(item, ast.ImportFrom) else item.names[0].name.split(".")[0]
        for item in ast.walk(ast.parse(source)) if isinstance(item, (ast.Import, ast.ImportFrom))
    }
    assert names <= set(sys.stdlib_module_names) | {"__future__"}


# ---------------------------------------------------------------- as a tool

def _documents(names: tuple[str, ...]) -> list[AppCommand]:
    commands = [item for name in names for item in _commands(name) if item.enabled]
    return [item.model_copy(update={"id": f"{item.id}_{place}"}) for place, item in enumerate(commands)]


@pytest.mark.parametrize("names", [("real/base64",), ("written/typer", "written/docopt", "real/jq", "real/podman_build")])
def test_the_description_works_with_the_existing_client_and_file(names):
    from app.services.integration_file import IntegrationFileService
    from app.services.integration_openapi import IntegrationOpenAPIClient

    commands = _documents(names)
    document = openapi_for_commands("Tools", commands)
    client = IntegrationOpenAPIClient(document, None)  # type: ignore[arg-type]
    operations = {f"run_{item.id}" for item in commands} | {"getJob", "getJobFile", "deleteJob"}
    for operation in operations:
        assert client.operation(operation)
    value = integration_file_for_commands(APP_ID, "Tools", "1.0.0", commands)
    assert {item["operation_id"] for item in value["operations"]} == operations
    followed = [value["async"]["operation_id"], *value["async"].get("more_operation_ids", [])]
    assert followed == [f"run_{item.id}" for item in commands] and value["async"]["status_operation_id"] == "getJob"

    manager, database = _manager()
    errors = IntegrationFileService(manager).validate(value)
    database.close()
    assert [error for error in errors if "endpoint" not in error] == []


def test_the_description_stays_small_enough_to_be_kept():
    commands = [item.model_copy(update={"id": f"c{number}_{item.id}"}) for number in range(30) for item in _commands("real/podman_build") if item.enabled]
    value = integration_file_for_commands(APP_ID, "Many", "1.0.0", commands)
    assert len(json.dumps(value).encode()) <= 56_000
    declared = {item["operation_id"] for item in value["operations"]}
    assert set(value["async"].get("more_operation_ids", [])) <= declared
    with pytest.raises(ValueError):
        integration_file_for_commands(APP_ID, "None", "1.0.0", [item for item in _commands("written/click_group")])


# ---------------------------------------------------------------- Python functions

LIBRARY = {
    "src/shapes/__init__.py": b"",
    "src/shapes/area.py": b'''"""Areas."""
from __future__ import annotations
import enum
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional
raise_on_import = open("imported.flag", "w").close()

class Colour(enum.Enum):
    RED = "red"
    BLUE = "blue"

@dataclass
class Box:
    width: int
    height: int = 2

def area(width: int, height: float = 2.0, unit: Literal["cm", "mm"] = "cm", *, double: bool = False) -> float:
    """Area of a rectangle.

    Args:
        width: How wide it is.
        height: How high it is.
    """
    return width * height * (2 if double else 1)

def longest(names: list[str], limit: Optional[int] = None) -> dict:
    return {"name": max(names, key=len), "limit": limit}

def shout(source_file: Path, output_file: Path, colour: Colour = Colour.RED) -> Path:
    """Writes the text in capitals."""
    output_file.write_text(source_file.read_text().upper() + colour.value)
    return output_file

def boxed(box: Box, extra: dict[str, int] | None = None) -> int:
    return box.width * box.height + sum((extra or {}).values())

async def later(word: str) -> str:
    return word * 2

def callback(run: "Callable[[int], int]") -> int:
    return run(1)

def untyped(a, b):
    return a

def _hidden(a: int) -> int:
    return a
''',
    "tests/test_area.py": b"def helper(a: int) -> int:\n    return a\n",
    "broken.py": b"def x(:\n",
}


def _call(folder: Path, commands: list[AppCommand], argv: list[str], command_id: str, args: dict, inputs: dict | None = None) -> tuple[Any, Path]:
    command = next(item for item in commands if item.id == command_id)
    output = folder / "output"
    shutil.rmtree(output, ignore_errors=True)
    done = subprocess.run([sys.executable, *argv[1:], *words.build_words(command, args, inputs or {}, str(output))], cwd=folder, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads((output / "result.json").read_text(encoding="utf-8"))["result"], output


def test_functions_of_a_library_become_commands(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    functions = python_functions(LIBRARY)
    assert not (tmp_path / "imported.flag").exists()        # nothing was run
    assert [item.name for item in functions] == ["area", "longest", "shout", "boxed", "later", "callback"]
    assert next(item for item in functions if item.name == "callback").problem
    assert functions[0].description == "Area of a rectangle." and functions[0].params[0].description == "How wide it is."
    with pytest.raises(ValueError):
        function_app_files(LIBRARY, ["shapes.area.callback"])
    with pytest.raises(ValueError):
        function_app_files(LIBRARY, ["os.system"])
    extra, commands, argv = function_app_files(LIBRARY, [item for item in functions if not item.problem])
    for name, content in {**LIBRARY, **extra}.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(content)
    (tmp_path / "in.txt").write_text("hello ")
    call = lambda *given, **more: _call(tmp_path, commands, argv, *given, **more)
    assert call("area", {"width": 3})[0] == 6.0
    assert call("area", {"width": 3, "height": 1.5, "unit": "mm", "double": True})[0] == 9.0
    assert call("longest", {"names": ["a", "ccc", "b=b"]})[0] == {"name": "ccc", "limit": None}
    result, output = call("shout", {"output_file": "big.txt", "colour": "blue"}, inputs={"source_file": str(tmp_path / "in.txt")})
    assert result == {"file": "big.txt"} and (output / "big.txt").read_text() == "HELLO blue"
    assert call("boxed", {"box": '{"width": 4}', "extra": '{"a": 1}'})[0] == 9
    assert call("later", {"word": "ab"})[0] == "abab"
    refused = subprocess.run([sys.executable, argv[1], "untyped"], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert refused.returncode == 2
    given = tmp_path / "values.json"
    given.write_text('{"width": 5}')
    done = subprocess.run([sys.executable, argv[1], "area", "--lynewright-output", "o2", f"--lynewright-json=@{given}"], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and json.loads((tmp_path / "o2" / "result.json").read_text())["result"] == 10.0


def test_a_package_can_offer_functions_of_its_private_files():
    files = {
        "kit/__init__.py": b"from ._inner import twice as double, plain\n", "kit/_inner.py": b"def twice(a: int) -> int:\n    return 2 * a\ndef plain(a: str) -> str:\n    return a\ndef hidden(a: str) -> str:\n    return a\n",
    }
    assert [(item.id, item.module, item.name) for item in python_functions(files)] == [("kit.double", "kit._inner", "twice"), ("kit.plain", "kit._inner", "plain")]


# ---------------------------------------------------------------- web services without a description

WEB = {
    "flask": ({"app.py": b"from flask import Flask, request\nfrom items import bp\napp = Flask(__name__)\napp.register_blueprint(bp, url_prefix='/api')\n@app.route('/hello/<int:number>', methods=['GET', 'POST'])\ndef hello(number):\n    '''Says hello.'''\n    return request.args.get('name', '')\n@app.route('/up', methods=['POST'])\ndef up():\n    f = request.files['photo']\n    return request.form['title']\n",
               "items.py": b"from flask import Blueprint\nbp = Blueprint('items', __name__)\n@bp.get('/items')\ndef items():\n    return []\n"},
              {("/hello/{number}", "get"), ("/hello/{number}", "post"), ("/up", "post"), ("/api/items", "get")}),
    "fastapi": ({"main.py": b"from fastapi import FastAPI, APIRouter\napp = FastAPI(openapi_url=None)\nr = APIRouter(prefix='/v1')\n@r.get('/things/{thing_id}')\nasync def thing(thing_id: int, q: str = ''):\n    return q\napp.include_router(r)\n"}, {("/v1/things/{thing_id}", "get")}),
    "express": ({"server.js": b"const express = require('express');\nconst app = express();\nconst users = require('./routes/users');\napp.use('/users', users);\n// app.get('/old', x)\napp.get('/ping', (req, res) => res.send(req.query.name));\napp.post('/notes', (req, res) => { const { title, text } = req.body; res.json({}) });\n",
                 "routes/users.js": b"const router = require('express').Router();\nrouter.get('/:id', (req, res) => res.json({}));\nrouter.route('/').get(list).post(create);\nmodule.exports = router;\n"},
                {("/ping", "get"), ("/notes", "post"), ("/users/{id}", "get"), ("/users", "get"), ("/users", "post")}),
    "django": ({"site/urls.py": b"from django.urls import path, include\nfrom django.contrib import admin\nurlpatterns = [path('admin/', admin.site.urls), path('shop/', include('shop.urls'))]\n",
                "shop/urls.py": b"from django.urls import path\nfrom . import views\nurlpatterns = [path('items/<int:pk>/', views.item, name='item')]\n",
                "shop/views.py": b"from django.http import JsonResponse\ndef item(request, pk):\n    return JsonResponse({'q': request.GET.get('q')})\n"}, {("/shop/items/{pk}/", "get")}),
    "go": ({"main.go": b'package main\nimport "net/http"\nfunc main() {\n mux := http.NewServeMux()\n mux.HandleFunc("GET /items/{id}", get)\n http.HandleFunc("/health", ok)\n v1 := r.Group("/v1")\n v1.POST("/things/:id", add)\n}\n'},
           {("/items/{id}", "get"), ("/health", "get"), ("/v1/things/{id}", "post")}),
    "sinatra": ({"app.rb": b"require 'sinatra'\nget '/hello/:name' do\n  'hi'\nend\n# get '/no' do\npost '/save' do\nend\n"}, {("/hello/{name}", "get"), ("/save", "post")}),
    "laravel": ({"routes/api.php": b"<?php\nRoute::get('/users/{user}', [UserController::class, 'show']);\nRoute::apiResource('photos', PhotoController::class);\n"},
                {("/api/users/{user}", "get"), ("/api/photos", "get"), ("/api/photos", "post"), ("/api/photos/{photo}", "get"), ("/api/photos/{photo}", "put"), ("/api/photos/{photo}", "delete")}),
}


@pytest.mark.parametrize("name", sorted(WEB))
def test_routes_become_a_draft(name):
    from app.services.integration_openapi import IntegrationOpenAPIClient

    files, wanted = WEB[name]
    document = openapi_for_web(files)
    assert document is not None and document["x-lynewright-draft"] and "Draft" in document["info"]["description"]
    found = {(path, method) for path, item in document["paths"].items() for method in item}
    assert found == wanted
    IntegrationOpenAPIClient(document, None)  # type: ignore[arg-type]


def test_values_of_routes_and_projects_without_routes():
    document = openapi_for_web(WEB["flask"][0])
    hello = document["paths"]["/hello/{number}"]["get"]
    assert [(item["name"], item["in"], item["schema"]["type"]) for item in hello["parameters"]] == [("number", "path", "integer"), ("name", "query", "string")]
    assert set(document["paths"]["/up"]["post"]["requestBody"]["content"]["multipart/form-data"]["schema"]["properties"]) == {"title", "photo"}
    notes = openapi_for_web(WEB["express"][0])["paths"]["/notes"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert set(notes["properties"]) == {"title", "text"}
    assert openapi_for_web({"a.py": b"print(1)", "b.js": b"axios.get('/x', y)", "c.py": b"from flask import (", "d.bin": b"\xff\x00"}) is None


# ---------------------------------------------------------------- real programs, when they are installed

def _run(program: list[str], command: AppCommand, args: dict, files: dict, folder: Path, stdin: bytes | None = None) -> bytes:
    """What the helper does, without a container: words, start, result."""
    name = words.output_name(command, args)
    given = words.build_words(command, args, {key: value for key, value in files.items()}, name)
    done = subprocess.run([*program, *given], cwd=folder, input=stdin or b"", capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")[-500:]
    return done.stdout if command.outputs["kind"] == "printed" else (folder / name).read_bytes()


def _read(program: list[str], name: str, help_words: tuple[str, ...] = ("--help",)) -> AppCommand:
    done = subprocess.run([*program, *help_words], stdin=subprocess.DEVNULL, capture_output=True, timeout=60, env={**os.environ, "COLUMNS": "200", "NO_COLOR": "1"})
    text = (done.stdout.strip() or done.stderr.strip()).decode("utf-8", "replace")
    return next(item for item in commands_from_help(name, text) if item.enabled)


def test_round_trip_with_python_programs(tmp_path):
    (tmp_path / "a.json").write_text('{"b": 1, "a": [2]}')
    command = _read([sys.executable, "-m", "json.tool"], "json.tool")
    result = _run([sys.executable, "-m", "json.tool"], command, {"sort_keys": True, "indent": 1}, {"infile": "a.json"}, tmp_path)
    assert json.loads(result) == {"a": [2], "b": 1} and result.index(b'"a"') < result.index(b'"b"') and b'\n "a"' in result


ROUND_TRIPS = [
    ("sort", {"reverse": True, "numeric_sort": True}, "file", b"1\n10\n9\n", b"10\n9\n1\n"), ("cut", {"delimiter": ",", "fields": "2"}, "file", b"a,b\nc,d\n", b"b\nd\n"),
    ("base64", {"wrap": 0}, "file", b"hello", b"aGVsbG8="), ("head", {"lines": "1"}, "file", b"x\ny\n", b"x\n"), ("fold", {"width": 2}, "file", b"abcd", b"ab\ncd"),
    ("nl", {"number_width": 2, "number_separator": ":"}, "file", b"x\n", b" 1:x\n"), ("paste", {"serial": True, "delimiters": "+"}, "file", b"a\nb\n", b"a+b\n"),
    ("jq", {"jq_filter": ".a", "compact_output": True}, "file", b'{"a": [1, 2]}', b"[1,2]\n"),
]


@pytest.mark.parametrize("name,args,field,content,wanted", ROUND_TRIPS, ids=[item[0] for item in ROUND_TRIPS])
def test_round_trip_with_common_programs(name, args, field, content, wanted, tmp_path):
    program = shutil.which(name)
    if program is None or os.name == "nt" and "system32" in program.lower():
        pytest.skip(f"{name} is not installed")
    (tmp_path / "in.txt").write_bytes(content)
    try:
        command = _read([program], name)
    except StopIteration:
        pytest.skip(f"this {name} has no help text")
    if not set(args) <= set(command.params):
        pytest.skip(f"another version of {name}")
    spec = command.inputs[field]
    result = _run([program], command, args, {field: ["in.txt"] if spec.get("repeat") else "in.txt"}, tmp_path)
    assert result.replace(b"\r\n", b"\n") == wanted
