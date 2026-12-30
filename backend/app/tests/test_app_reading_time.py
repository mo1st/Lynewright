"""Texts of strangers must never keep the server busy: the time to read them grows with their length and no faster.

The readers are asked directly here, without the second process and its time limit (see test_app_reading.py).
"""
from __future__ import annotations

import json
import random
import time
from collections.abc import Callable
from typing import Any

import pytest

from app.services import app_wrappers_web, apps_openapi
from app.services.app_setup import _numbers, load_recipes, look_at_source, version_fits
from app.services.app_wrappers_commands import parse_commands
from app.services.app_wrappers_python import find_functions
from app.services.integration_openapi import MAX_DOCUMENT_BYTES, IntegrationOpenAPIClient
from app.services.platform_services import PlatformValidationError

SECONDS = 2.0
RECIPES = load_recipes()


def _seconds(work: Callable[[], Any]) -> float:
    began = time.perf_counter()
    try:
        work()
    except (PlatformValidationError, ValueError):
        pass            # to refuse a text quickly is a good answer
    return time.perf_counter() - began


def _look(name: str, text: str) -> Callable[[], Any]:
    beside = {".env.example": {"package.json": '{"name": "x", "scripts": {"start": "node a.js"}}'}, "go.sum": {"go.mod": "module x\n"}}
    return lambda: look_at_source({name: text, **beside.get(name, {})}, recipes=RECIPES)


def _describe(body: str) -> Callable[[], Any]:
    def work() -> None:
        document = apps_openapi.parse_here(body.encode())
        if document is not None:
            apps_openapi.prepare_here(document, title="App")
    return work


def _answers(document: dict[str, Any] | str) -> Callable[[], Any]:
    def work() -> None:
        client = IntegrationOpenAPIClient(document, None)  # type: ignore[arg-type]
        for item in client.operations():
            client.answer_schema(item.operation_id)
    return work


def _help(text: str) -> Callable[[], Any]:
    return lambda: parse_commands("tool", text)


def _bomb(levels: int = 9) -> str:
    lines = ["openapi: 3.0.0", "info: {title: x, version: '1'}", "x-a0: &a0 [a, b, c, d, e, f, g, h, i, j]"]
    lines += [f"x-a{level}: &a{level} [{', '.join([f'*a{level - 1}'] * 10)}]" for level in range(1, levels)]
    return "\n".join([*lines, "paths:", "  /x:", "    get:", "      parameters:", f"        - {{name: q, in: query, schema: {{type: string, enum: *a{levels - 1}}}}}",
                      "      responses: {'200': {description: ok}}", ""])


def _merge_bomb(levels: int = 25) -> str:
    lines = ["openapi: 3.0.0", "x-0: &m0 {a: 1}"] + [f"x-{level}: &m{level} {{<<: [{', '.join([f'*m{level - 1}'] * 9)}]}}" for level in range(1, levels)]
    return "\n".join([*lines, "paths: {/x: {get: {responses: {}}}}", ""])


def _operation(schema: Any, name: Any = "x") -> dict[str, Any]:
    return {"operationId": str(name), "responses": {"200": {"description": "ok", "content": {"application/json": {"schema": schema}}}}}


def _document(paths: dict[str, Any], **schemas: Any) -> dict[str, Any]:
    return {"openapi": "3.0.3", "info": {"title": "x", "version": "1"}, "paths": paths, "components": {"schemas": schemas}}


def _shared_paths() -> str:
    values = ", ".join(f"value{number}" for number in range(3_000))
    return ("openapi: 3.0.0\npaths:\n  /a0: &one\n    get:\n      parameters: [{name: q, in: query, schema: {type: string, enum: [" + values
            + "]}}]\n      responses: {'200': {description: ok}}\n" + "".join(f"  /a{number}: *one\n" for number in range(1, 20_000)))


ITSELF = {"$ref": "#/components/schemas/N"}
PROVEN: dict[str, Callable[[], Callable[[], Any]]] = {
    "comments in pom.xml": lambda: _look("pom.xml", "<project><dependency>" + "<!---->" * 60_000),
    "open comments in pom.xml": lambda: _look("pom.xml", "<project><dependency>" + "<!--" * 100_000),
    "empty lines in .env.example": lambda: _look(".env.example", "\n" * 400_000),
    "blank lines in .env.example": lambda: _look(".env.example", " \n" * 200_000),
    "blanks in go.mod": lambda: _look("go.mod", "module x\n" + " " * 400_000 + "x"),
    "blocks in go.mod": lambda: _look("go.mod", "module x\n" + "require (" * 40_000),
    "blanks in a Gemfile": lambda: _look("Gemfile", "gem 'rails'\n" + "ruby " + " " * 400_000 + "x"),
    "lines in a Gemfile": lambda: _look("Gemfile", "\n" * 200_000 + "gem" * 60_000),
    "a long version rule": lambda: lambda: version_fits("1.2.3", "a" * 400_000),
    "a version rule of many blanks": lambda: lambda: version_fits("1.2.3", "1 " * 100_000 + " " * 200_000 + "- "),
    "a very long number": lambda: lambda: _numbers("9" * 400_000),
    "aliases in aliases": lambda: _describe(_bomb()),
    "merged keys in merged keys": lambda: _describe(_merge_bomb()),
    "aliases for an integration": lambda: _answers(_bomb()),
    "many paths with the same content": lambda: _describe(_shared_paths()),
    "a path of many brackets": lambda: _describe(json.dumps(_document({"/" + "{" * 400_000: {"get": _operation({})}}))),
    "a schema that is its own part": lambda: _answers(_document({"/x": {"get": _operation(ITSELF)}}, N={"allOf": [ITSELF] * 2_000})),
    "a schema that is its own part, for many": lambda: _answers(_document(
        {f"/x{number}": {"get": _operation(ITSELF, number)} for number in range(1_500)}, N={"allOf": [ITSELF] * 30, "items": ITSELF, "properties": {"a": ITSELF}})),
    "a schema with a very long title": lambda: _answers(_document(
        {f"/x{number}": {"get": _operation({"properties": {f"p{field}": {"$ref": "#/components/schemas/T"} for field in range(20)}}, number)} for number in range(300)},
        T={"type": "string", "title": "t" * 500_000})),
    "defaults in a help text": lambda: _help("Usage: tool [options]\n\nOptions:\n  --name NAME  " + "(default " * 25_000),
    "groups in groups of a usage line": lambda: _help("Usage: x " + "[a|" * 600),
    "groups in groups of many usage lines": lambda: _help("Usage: x " + "[a|" * 500 + "\n" + ("       x " + "[a|<b>|" * 250 + "\n") * 60),
    "very many arguments": lambda: _help("Usage: x " + ("(a|b)" * 400 + "\n       x ") * 60),
    "defaults on many lines of a help text": lambda: _help("Usage: tool [options]\n\nOptions:\n  --name NAME  text\n" + "               (default \n" * 10_000),
}


@pytest.mark.parametrize("case", PROVEN)
def test_what_once_stopped_the_server_is_read_quickly(case: str) -> None:
    work = PROVEN[case]()
    assert min(_seconds(work) for _ in range(2)) < SECONDS


# Pieces that the patterns of each reader look for. Repeated and mixed, they find most of what is slow.
_COMMON = [" ", "\n", " \n", "\t", "\"", "'", "(", "[", "{", "<", "#", "//", "/*", "a", "1", ".", "-", "=", ":", ",", "\\", "\\\n", "a.", "a ", "a\n", "1.", "\u0660", "é"]
_CODE = ["ListenAndServe", ".listen(", "port = ", ".bind((\"", "https://a", "https://a.a-", "os.environ[", "env ", "getenv(", "PORT", "app.get(\"/", "@app.get('/",
         "http.HandleFunc(\"", "import a\n", "from a import b\n", "def f(a: int):\n", "class A:\n", "Flask(", "a: a = Flask(", "require(", "@Get('", "router.use(", "`", "do\n", "get '/a' do\n",
         "static void main(", "fun main(", "#[get(\"/", "import(", "'''", '"""', "http.createServer(", "InetSocketAddress(\"", "HTTPServer((", "{a, b} = req.body", "sqlite3"]
_FILES = {
    "pom.xml": ["<dependency>", "<!--", "-->", "<!---->", "<groupId>", "</groupId>", "<artifactId>a</artifactId>", "<java.version>", "<release>", "<dependency><groupId>a</groupId>"],
    ".env.example": ["export ", "A=", "# ", "#A=", "A_B=1\n", "A", "export A", "  # "],
    "go.mod": ["module a\n", "require (", "require a v1\n", "go 1.2\n", ")", "\ta v1 // indirect\n", "tool "],
    "Gemfile": ["gem 'a'", "gem (", "ruby '1", "ruby ", "source '", ", '~> 1'"],
    "a.gemspec": ["add_dependency 'a'", "add_runtime_dependency (", "s.executables = ", "%w[", "<<", ".required_ruby_version = "],
    "requirements.txt": ["a==1\n", "a[b]", "-e ./a\n", "a>=1,<2;", "--hash=", "a @ https://a"],
    "pyproject.toml": ["[project]\n", "a = 1\n", "[a.b]\n", "[[a]]\n", "a.b = 1\n", "a = [", "{a=1}", "requires-python = \">=3\"\n"],
    "Cargo.toml": ["[dependencies]\n", "[[bin]]\n", "a = \"1\"\n", "[a.a", ".a"],
    "setup.py": ["setup(", "install_requires=[", "'a',", "entry_points={", "console_scripts"],
    "package.json": ["{\"a\":", "{\"scripts\":{", "\"start\":\"node a\",", "[", "\"engines\": {", "\"node\": \""],
    "composer.json": ["{\"require\":{", "\"php\": \"", "\"a\":\"1\","],
    "build.gradle": ["implementation 'a:a:1'", "JavaVersion.VERSION_", "sourceCompatibility = ", "\"a:a", ":a", "mainClass = '", "languageVersion"],
    "a.csproj": ["<PackageReference Include=\"a\"", "<TargetFramework>", "net8.0", "<OutputType>Exe", "Sdk=\"", "<!--"],
    "Procfile": ["web: a\n", "web:", "worker: a\n", "release: "],
    "Dockerfile": ["FROM a\n", "FROM a AS a\n", "FROM ", " AS ", "COPY a b\n", "COPY --from=a ", "ARG a=1\n", "ARG ", "${a", "${a:-", "EXPOSE 1\n", "ENV A=", "CMD [\"a\"]\n", "CMD ", "ENTRYPOINT [", "--a "],
    "README.md": ["```\n", "docker run ", "-p 1:1 ", "$ a\n", "# a\n", "[a](b", "pip install a\n"],
    "main.py": _CODE, "server.js": _CODE, "main.go": _CODE, "A.java": _CODE, "app.rb": _CODE, "main.rs": _CODE, "index.php": _CODE, "Program.cs": _CODE,
}
_HELP = ["(default ", "[default: a]", "Usage: tool ", "Options:\n", "  --a A  ", "  -a, --a=<a>  ", "[--a]", "[a|", "<a>", "...", "[a...] ", "  a  a\n", "Commands:\n", "possible values: ",
         "[possible values: a, b]", "{a,b}", "{a,", "\"a\", ", "\"a\" or ", "one of a, b, ", "a (a, b", "[env: A=", "  ", "\u2026", "\u2502 ", "\x1b[1m", "a\x08a", "[-a", "| ", "  -a ", "--no-", "-a A ", "    a", "or ", "a, "]
_YAML = ["openapi: 3.0.0\npaths:\n", "  /a{a}:\n", "    get:\n", "      responses: {}\n", "&a [", "*a, ", "- ", "? ", "{a: ", "!!int ", "\"a\\\n", "a: b\n", "| \n", "<<: "]

_ROUTES = {
    "a.js": ("const app = require('express')()\n", ["app.get('/a', ", "app.use('/a', b)\n", "router.route('/a')", ".post(", "req.body.", "const {a, b} = req.body", "const { a, ", "Router(", "req.query.a ", "/*", "*/", "`", "(req, res) => {\n", "})\n"]),
    "a.py": ("from flask import Flask\napp = Flask(__name__)\n", ["@app.route('/a')\ndef a():\n    return 1\n", "@app.get('/<int:a>')\n", "def a(b: int):\n    request.form['a']\n", "path('a', b),\n", "app.include_router(a)\n", "urlpatterns = [\n"]),
    "a.go": ("package main\n", ["http.HandleFunc(\"/a\", a)\n", "r.GET(\"/a\", b)\n", "r.Group(\"/a\")", "a := r.Group(\"/a\")\n", "func a(", "FormValue(\"a\")", "\"GET /a", "json:\"a\"`\n", "type a struct {\n"]),
    "a.rb": ("require 'sinatra'\n", ["get '/a' do\n", "post '/a'", "params[:a]", "params['a", "do\n", "end\n", "=begin\n", "=end\n"]),
    "a.php": ("<?php\nRoute::get('/a', 'b');\n", ["Route::get('/a', ", "Route::post('", "Route::prefix('a')->", "->group(function () {\n", "$request->input('a')", "[A::class, 'b']", "});\n"]),
}


def _mixed(rnd: random.Random, own: list[str], size: int) -> Callable[[int], str]:
    """A recipe for texts of any length that all have the same form."""
    pieces = [rnd.choice(own) if rnd.random() < 0.7 else rnd.choice(_COMMON) for _ in range(rnd.choice([1, 1, 2, 2, 3, 5]))]
    pieces = [piece * rnd.choice([1, 1, 1, 2, 30]) for piece in pieces]
    start, unit, end = rnd.choice(own) if rnd.random() < 0.5 else "", "".join(pieces), rnd.choice(["", "\x01", "\n", "a"])
    return lambda times: start + unit * (size // len(unit) + 1) * times + end


READERS: dict[str, tuple[list[str], int, Callable[[str], Callable[[], Any]]]] = {
    **{name: (own, 8_000, lambda text, name=name: _look(name, text)) for name, own in _FILES.items()},
    "help text": (_HELP, 8_000, _help),
    "usage line": (["[a|", "[a", "|", "<a>", "(a|b)", "{a|b}", "[-a", "[--a A]", "...", "]", ")", "} ", " a", "[...", "[a ...]", "\n       tool ", " or tool ", "A|", "--a=<a>", "[=a]"],
                   8_000, lambda text: _help("Usage: tool " + text)),
    "description": (_YAML, 4_000, lambda text: _describe("openapi: 3.0.0\npaths: {}\n" + text)),
    "paths": (["{a}", "{", "a", "/", "}", "-"], 8_000, lambda text: _describe(json.dumps(_document({f"/{text[:100]}{number}": {"get": _operation({"title": text[:200]}, number)} for number in range(max(1, len(text) // 100))})))),
    "Python functions": (_CODE + ["def f(a: 'list[int]' = 1) -> str:\n    '''a\n", "    :param a: a\n", "    a (int): a\n", "Args:\n"], 8_000, lambda text: lambda: find_functions({"a.py": text.encode()})),
    "a note of a function": ([":param a: a\n", "a (int): a\n", "Args:\n", "Parameters\n----\n", "a : int\n", "    a\n", "a ("], 8_000,
                             lambda text: lambda: find_functions({"a.py": f"def f(a: int) -> int:\n    {text!r}\n    return a\n".encode()})),
    **{f"routes in {name}": (own, 8_000, lambda text, name=name, start=start: lambda: app_wrappers_web.openapi_for_web({name: (start + text).encode()}))
       for name, (start, own) in _ROUTES.items()},
}


@pytest.mark.parametrize("reader", READERS)
def test_twice_the_text_takes_about_twice_the_time(reader: str) -> None:
    own, size, prepare = READERS[reader]
    rnd = random.Random(f"{reader} 1")
    for _ in range(5):
        text = _mixed(rnd, own, size)
        small, large = prepare(text(1)), prepare(text(4))

        def grows_too_fast(tries: int) -> bool:
            # Four times the text: a linear reader needs 4 times as long, a quadratic one 16 times. Short times say nothing.
            slow = min(_seconds(large) for _ in range(tries))
            return slow > 0.15 and slow > 9 * min(_seconds(small) for _ in range(tries))

        assert not (grows_too_fast(1) and grows_too_fast(3)), (reader, text(1)[:300])


def test_ordinary_descriptions_with_shared_parts_still_work() -> None:
    text = """
openapi: 3.0.3
info: {title: Shop, version: '1'}
x-page: &page {name: page, in: query, schema: {type: integer, minimum: 1}}
x-good: &good {'200': {description: ok, content: {application/json: {schema: {type: object, properties: {id: {type: string}}}}}}}
paths:
  /orders: {get: {operationId: orders, parameters: [*page], responses: *good}}
  /items: {get: {operationId: items, parameters: [*page], responses: {<<: *good, '404': {description: none}}}}
"""
    client = IntegrationOpenAPIClient(text, None)  # type: ignore[arg-type]
    assert [client.answer_schema(name)["properties"] for name in ("orders", "items")] == [{"id": {"type": "string"}}] * 2  # type: ignore[index]
    document = apps_openapi.parse_here(text.encode())
    assert document is not None
    prepared = apps_openapi.prepare_here(document, title="Shop")
    assert [item["operation_id"] for item in prepared["operations"]] == ["orders", "items"]
    assert prepared["document"]["paths"]["/items"]["get"]["parameters"][0]["schema"] == {"type": "integer", "minimum": 1}


def test_a_description_that_repeats_itself_too_often_is_refused_with_a_reason() -> None:
    for text in (_bomb(), _merge_bomb(), "openapi: 3.0.0\npaths: &a {/x: *a}\n"):
        with pytest.raises(PlatformValidationError, match="repeats its parts too often|contains itself"):
            apps_openapi.parse_here(text.encode())
        with pytest.raises(PlatformValidationError, match="repeats its parts too often|contains itself"):
            IntegrationOpenAPIClient(text, None)  # type: ignore[arg-type]
    part: list[Any] = ["a"] * 10
    for _ in range(12):
        part = [part] * 10
    with pytest.raises(PlatformValidationError, match="1 MB"):       # the same as objects, from an integration file
        IntegrationOpenAPIClient(_document({"/x": {"get": {**_operation({}), "x-a": part}}}), None)  # type: ignore[arg-type]
    assert MAX_DOCUMENT_BYTES == 1_000_000
    assert apps_openapi.parse_here(b"<html><body>openapi paths</body></html>") is None
