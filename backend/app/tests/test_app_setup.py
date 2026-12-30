"""Finding the language of a project and writing its plan. The recipes are proven with real containers separately."""
from __future__ import annotations

import gzip
import io
import json
from pathlib import Path
import re
import tarfile

import pytest
import yaml

from app.services import app_setup
from app.services.app_setup import (
    archive_from_files, explain_plan, files_from_archive, image_admitted, inspect_archive, inspect_source, load_recipes, recipe_sha256, version_fits,
)
from app.services.platform_services import PlatformValidationError
from execution_contracts.apps import AppPlan, plan_sha256

PROJECTS = Path(__file__).parent / "fixtures" / "app_projects"


def project(name: str) -> dict[str, bytes]:
    folder = PROJECTS / name
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


def asked(result: app_setup.AppInspection) -> dict[str, dict]:
    return {item["id"]: item for item in result.questions}


# ---- recipes


def test_every_bundled_recipe_is_valid():
    recipes = load_recipes()
    assert recipes.problems == []
    assert {"python", "node", "go", "rust", "java", "java-gradle", "ruby", "php", "dotnet", "static", "bun", "deno"} <= set(recipes)
    assert len(list(app_setup.RECIPE_FOLDER.glob("[a-z]*.yaml"))) == len(recipes)
    for recipe in recipes.values():
        assert recipe.variants[-1].when_files == [] or set(recipe.detect_files) <= {name for item in recipe.variants for name in item.when_files}
        assert recipe.notes
        for image in {recipe.build_image, recipe.run_image, *(value for item in recipe.versions.values() for value in item.values())}:
            assert re.search(r":[\w.-]*(?:\d|bookworm)", image) and not image.endswith(":latest"), image


# A tool that would download, unless the words after it say that it works without network.
NEEDS_NETWORK = re.compile(
    r"\b(?:curl|wget|git clone|apt-get|apk add|npm (?:ci|install)|pnpm (?:install|add)|yarn (?:install|add)|npx|go (?:get|install|mod download)"
    r"|cargo (?:fetch|install)|gem install|bundle (?:cache|update)|composer (?:install|update|require)|dotnet restore|bun (?:install|add)|deno (?:install|cache)|pip download)\b")
OFFLINE = {"pip install": "--no-index", "cargo build": "--offline", "mvn": "--offline", "gradle": "--offline", "bundle install": "--local",
           "dotnet publish": "--no-restore"}


@pytest.mark.parametrize("name", sorted(load_recipes()))
def test_steps_keep_download_and_build_apart(name: str):
    recipe = load_recipes()[name]
    for variant in recipe.variants:
        assert not variant.fetch or variant.build_hosts, f"{variant.id} downloads from nowhere"
        for step in variant.build:
            words = " ".join(step.argv).replace('"-m", "pip", "install"', "pip install").replace('"', "").replace(",", "")
            if words.startswith("dotnet restore") and variant.when_files == ["@alone"]:
                continue  # without packages it only writes down the parts of the project
            assert not NEEDS_NETWORK.search(words), f"{name}/{variant.id}: {words[:120]}"
            for tool, switch in OFFLINE.items():
                if words.startswith(tool) or f" {tool} " in words:
                    assert switch in words, f"{name}/{variant.id} builds without {switch}"
        for step in variant.fetch:
            words = " ".join(step.argv)
            assert not re.search(r"\b(?:npm|yarn|pnpm|bun) run\b|\bcargo build\b|\bgo build\b|\bmvn\b.*\bpackage\b|\bdotnet (?:build|publish)\b", words), words
            if re.match(r"(?:npm|pnpm|bun|composer) (?:ci|install)\b", words):
                assert "--ignore-scripts" in words or "--no-scripts" in words, words


def test_python_code_inside_recipes_compiles():
    count = 0
    for recipe in load_recipes().values():
        for step in [step for variant in recipe.variants for step in [*variant.fetch, *variant.build]]:
            if step.argv[:2] == ["python", "-c"]:
                compile(step.argv[2], recipe.id, "exec")
                count += 1
    assert count


def test_own_folder_adds_replaces_and_reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    recipe = {"format": "lynewright-app-recipe/1", "id": "lua", "name": "Lua", "detect_files": ["main.lua"], "build_image": "docker.io/library/debian:12",
              "run_image": "docker.io/library/debian:12", "variants": [{"id": "plain"}], "starts": [{"when_file": "main.lua", "argv": ["lua", "main.lua"]}]}
    (tmp_path / "lua.yaml").write_text(yaml.safe_dump(recipe), encoding="utf-8")
    (tmp_path / "static.yaml").write_text(yaml.safe_dump({**recipe, "id": "static", "name": "My pages"}), encoding="utf-8")
    (tmp_path / "broken.yaml").write_text("format: [", encoding="utf-8")
    (tmp_path / "typo.yaml").write_text(yaml.safe_dump({**recipe, "id": "typo", "colour": "red"}), encoding="utf-8")
    (tmp_path / "far.yaml").write_text(yaml.safe_dump({**recipe, "id": "far", "run_image": "registry.example.com/a/b:1"}), encoding="utf-8")
    monkeypatch.setenv("LYNEWRIGHT_APP_RECIPES_DIR", str(tmp_path))
    recipes = load_recipes()
    assert recipes["static"].name == "My pages" and "python" in recipes
    assert {text.split()[0] for text in recipes.problems} == {"broken.yaml", "typo.yaml", "far.yaml"}
    assert "typo" not in recipes and "far" not in recipes
    result = inspect_source({"main.lua": "print(1)"}, recipes=recipes)
    assert result.language == "lua" and result.plan.recipe_sha256 == recipe_sha256(recipes["lua"])


def test_registries(monkeypatch: pytest.MonkeyPatch):
    assert image_admitted("python:3.13") and image_admitted("ghcr.io/a/b:1") and image_admitted("owner/image:1")
    assert not image_admitted("registry.example.com/a:1") and not image_admitted("localhost/a:1")
    monkeypatch.setenv("LYNEWRIGHT_APP_REGISTRIES", "registry.example.com, ghcr.io")
    assert image_admitted("registry.example.com/a:1") and not image_admitted("python:3.13")


# ---- the example projects


@pytest.mark.parametrize(("name", "language", "tool", "kind", "argv"), [
    ("python", "python", "pip", "service", ["python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080"]),
    ("python-package", "python", "pip", "command", ["python", "/app/.lw/py/bin/word-tools"]),
    ("node", "node", "npm", "service", ["npm", "start"]),
    ("node-typescript", "node", "npm-unlocked", "service", ["npm", "start"]),
    ("go", "go", "modules", "service", ["/app/.out/bin/greeting"]),
    ("rust", "rust", "unlocked", "service", ["/app/.out/bin/greeting"]),
    ("java", "java", "maven", "service", ["java", "-cp", "/app/.out/lib/*:/app/.out/app.jar", "example.greeting.Main"]),
    ("java-gradle", "java-gradle", "gradle", "service", ["java", "-cp", "/app/.out/lib/*:/app/.out/app.jar", "example.greeting.Main"]),
    ("php", "php", "composer", "service", ["php", "-S", "0.0.0.0:8080", "-t", "public"]),
    ("ruby", "ruby", "bundler", "service", ["bundle", "exec", "ruby", "app.rb", "-o", "0.0.0.0", "-p", "8080"]),
    ("dotnet", "dotnet", "dotnet", "service", ["dotnet", "/app/.out/Greeting.dll"]),
    ("static", "static", "pages", "service", ["/app/.out/caddy", "run", "--config", "/app/.out/Caddyfile", "--adapter", "caddyfile"]),
    ("bun", "bun", "unlocked", "service", ["bun", "index.ts"]),
])
def test_example_projects(name: str, language: str, tool: str, kind: str, argv: list[str]):
    result = inspect_source(project(name))
    assert result.plan is not None, result
    assert (result.language, result.hints["package_tool"], result.plan.kind, result.plan.argv) == (language, tool, kind, argv)
    assert result.confidence >= 0.8 and "kind" not in asked(result) and "start" not in asked(result)
    assert len(plan_sha256(result.plan)) == 64
    assert AppPlan.model_validate_json(result.plan.model_dump_json()) == result.plan
    json.dumps(result.to_dict())
    text = " ".join(result.explain)
    assert "without any network" in text and "cannot reach the internet" in text
    assert not re.search(r"\{(?:port|root|file|module|version|\d)\}", json.dumps(result.plan.model_dump()).replace("{port:", ""))


GO_ALONE = 'package main\n\nimport "net/http"\n\nfunc main() { http.ListenAndServe(":8080", nil) }\n'
ALONE = {
    "python": {"app.py": "import json\nprint(json.dumps(1))\n"},
    "python-names-itself": {"app.py": "import helper\n", "helper.py": "", "requirements.txt": "# nothing yet\n", "pyproject.toml": '[project]\nname = "a"\ndependencies = []\n'},
    "node": {"package.json": '{"scripts": {"start": "node server.js"}}', "server.js": "require('http').createServer().listen(process.env.PORT)"},
    "go": {"go.mod": "module a.example/x\n\ngo 1.24\n", "main.go": GO_ALONE},
    "rust": {"Cargo.toml": '[package]\nname = "a"\n', "src/main.rs": "fn main() {}"},
    "php": {"composer.json": '{"require": {"php": ">=8.2", "ext-json": "*"}}', "index.php": "<?php echo 1;"},
    "dotnet": {"A.csproj": '<Project Sdk="Microsoft.NET.Sdk.Web"><TargetFramework>net10.0</TargetFramework></Project>', "Program.cs": ""},
    "ruby": {"app.rb": "puts 1"}, "bun": {"bunfig.toml": "", "index.ts": ""}, "deno": {"deno.json": "{}", "main.ts": ""},
}


@pytest.mark.parametrize("name", sorted(ALONE))
def test_a_project_without_packages_needs_no_website(name: str):
    result = inspect_source(ALONE[name])
    assert result.language == name.partition("-")[0] and result.hints["package_tool"] == "alone"
    assert result.plan.fetch == [] and result.plan.build_hosts == []
    assert "can reach only" not in " ".join(result.explain)


@pytest.mark.parametrize(("name", "file", "text"), [
    ("python", "requirements.txt", "flask\n"), ("python", "requirements.txt", "-r more.txt\n"), ("python", "setup.py", "import setuptools\nsetuptools.setup()\n"),
    ("python", "pyproject.toml", '[build-system]\nrequires = ["hatchling"]\n'), ("python", "pyproject.toml", '[project]\ndynamic = ["version", "dependencies"]\n'),
    ("python", "pyproject.toml", "[broken"), ("node", "package.json", '{"scripts": {"start": "node server.js"}, "devDependencies": {"typescript": "5"}}'),
    ("go", "go.mod", "module a.example/x\n\nrequire (\n\tb.example/y v1.0.0\n)\n"), ("rust", "Cargo.toml", '[package]\nname = "a"\n[build-dependencies]\ncc = "1"\n'),
    ("php", "composer.json", '{"require": {"php": ">=8.2", "nikic/fast-route": "^1"}}'), ("ruby", "Gemfile", 'gem "puma"\n'), ("deno", "main.ts", 'import { a } from "jsr:@a/b";'),
    ("dotnet", "Directory.Packages.props", "<Project/>"),
])
def test_one_package_is_enough_to_download(name: str, file: str, text: str):
    result = inspect_source({**ALONE[name], file: text})
    assert result.hints["package_tool"] != "alone" and result.draft["fetch"] and result.draft["build_hosts"]


def test_bundled_starters_need_no_website():
    folder = app_setup.RECIPE_FOLDER.parent / "app_starters"
    common = {f"kit/{path.name}": path.read_bytes() for path in (folder / "kit").iterdir() if path.is_file()}
    programs = sorted(folder.glob("*/app.py"))
    assert programs
    for program in programs:
        result = inspect_source({**{f"{path.stem}{path.suffix}": path.read_bytes() for path in program.parent.glob("*.py")}, **common})
        assert result.language == "python" and result.plan.fetch == result.plan.build == [] and result.plan.build_hosts == []
        assert not [text for text in result.warnings if "no file names its packages" in text], program.parent.name


def test_a_package_that_no_file_names_is_told():
    assert "requests" in " ".join(inspect_source({"main.py": "import requests, json\nimport helper\n", "helper.py": ""}).warnings)


def test_finished_pages_are_shown_instead_of_a_development_server():
    files = project("node-pages")
    assert inspect_source(files).plan.argv[:2] == ["node", "-e"]
    data = json.loads(files["package.json"])
    data["scripts"]["start"] = "vite --host"
    result = inspect_source({**files, "package.json": json.dumps(data)})
    assert result.plan.argv[:2] == ["node", "-e"]
    assert "(a short built-in script)" in " ".join(result.explain)


def test_fastapi_describes_itself():
    plan = inspect_source(project("python")).plan
    assert (plan.speaks, plan.speaks_path, plan.health.path) == ("openapi", "/openapi.json", "/health")


# ---- what else a project can say


@pytest.mark.parametrize(("version", "wanted", "fits"), [
    ("3.13", ">=3.11,<4", True), ("3.13", ">=3.9, <3.13", False), ("3.12", "==3.12.*", True), ("3.13", "~=3.11", True), ("3.13", "~=3.11.2", False),
    ("3.12", "3.12.4", True), ("3.12", "3.1", False), ("24", ">=20", True), ("24", "^22 || ^24", True), ("22", "18 - 22", True), ("24", "20.x", False),
    ("22", "v22.11.0", True), ("20", ">20", False), ("3.4", "~> 3.3", True), ("3.4", "~> 3.3.1", False), ("8.4", "^8.2", True), ("8.4", "~8.2.0", False),
    ("3.12", "<=3.12", True), ("3.13", "!=3.13.1", True), ("20", "<20", False),
])
def test_version_wishes(version: str, wanted: str, fits: bool):
    assert version_fits(version, wanted) is fits


@pytest.mark.parametrize(("files", "image"), [
    ({"main.py": "print(1)", ".python-version": "3.11.9\n"}, "python:3.11-slim"),
    ({"main.py": "print(1)", "pyproject.toml": '[project]\nname = "a"\nrequires-python = ">=3.10,<3.13"\n'}, "python:3.12-slim"),
    ({"server.js": "", "package.json": "{}", ".nvmrc": "lts/*"}, "node:24-"),
    ({"server.js": "", "package.json": '{"engines": {"npm": ">=9", "node": "^22.4"}}'}, "node:22-"),
    ({"go.mod": "module a.example/x\n\ngo 1.27.1\n", "main.go": "package main\n\nfunc main() {}\n"}, "golang:1.27-"),
    ({"go.mod": "module a.example/x\n\ngo 1.18\n", "main.go": "package main\n\nfunc main() {}\n"}, "golang:1.26-"),
    ({"config.ru": "", "Gemfile": 'ruby "~> 3.3.1"\n'}, "ruby:3.3-"),
    ({"A.csproj": '<Project Sdk="Microsoft.NET.Sdk.Web"><TargetFramework>net8.0</TargetFramework></Project>'}, "sdk:8.0"),
    ({"pom.xml": "<project><java.version>1.8</java.version></project>", "src/main/java/A.java": "class A { public static void main(String[] a) {} }"}, "temurin-21"),
    ({"pom.xml": "<project><java.version>25</java.version></project>", "src/main/java/A.java": "class A { public static void main(String[] a) {} }"}, "temurin-25"),
])
def test_the_wanted_version_is_used(files: dict[str, str], image: str):
    result = inspect_source(files)
    assert image in result.plan.build_image and "version" not in asked(result)


def test_a_version_that_is_not_offered_is_a_question():
    files = {"main.py": "print(1)", ".python-version": "2.7"}
    result = inspect_source(files)
    assert "2.7" in " ".join(result.warnings) and "3.13" in [item["value"] for item in asked(result)["version"]["choices"]]
    assert "python:3.11" in inspect_source(files, version="3.11").plan.build_image
    with pytest.raises(PlatformValidationError):
        inspect_source(files, version="2.7")


@pytest.mark.parametrize(("lock", "tool"), [("uv.lock", "uv"), ("poetry.lock", "poetry"), ("", "pip")])
def test_python_package_tools(lock: str, tool: str):
    files = {"pyproject.toml": '[project]\nname = "a"\ndependencies = ["flask"]\n', "web.py": "from flask import Flask\nsite = Flask(__name__)\n", **({lock: ""} if lock else {})}
    result = inspect_source(files)
    assert result.hints["package_tool"] == tool
    assert result.plan.argv == ["python", "-m", "flask", "--app", "web:site", "run", "--host", "0.0.0.0", "--port", "8080"]


@pytest.mark.parametrize(("lock", "tool"), [("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"), ("package-lock.json", "npm")])
def test_node_package_tools(lock: str, tool: str):
    needs = '"dependencies": {"hono": "4"}'
    assert inspect_source({"package.json": '{"scripts": {"start": "node a.js"}, %s}' % needs, "a.js": "", lock: "{}"}).hints["package_tool"] == tool
    assert inspect_source({"package.json": "{%s}" % needs, "index.js": "", "yarn.lock": "", ".yarnrc.yml": ""}).hints["package_tool"] == "yarn-berry"


def test_settings_secrets_and_addresses_are_questions_without_values():
    result = inspect_source({
        "main.py": 'import os, requests\nfrom fastapi import FastAPI\napp = FastAPI()\nkey = os.environ["MAIL_API_KEY"]\n'
                   'requests.get("https://api.weather.example.dev/v1")\n# see https://docs.other.dev/\n',
        "requirements.txt": "fastapi\nrequests\n", ".env.example": "GREETING=hello\nDATABASE_URL=postgres://user:hunter2@db/x\nPORT=3000\n",
    })
    questions = asked(result)
    assert {"secret:MAIL_API_KEY", "secret:DATABASE_URL", "setting:GREETING"} <= set(questions) and "setting:PORT" not in questions
    assert [item["value"] for item in questions["hosts"]["choices"]] == ["api.weather.example.dev"]
    assert "hunter2" not in json.dumps(result.to_dict())
    assert result.plan.hosts == [] and result.plan.secrets == []


def test_kinds_of_programs():
    worker = inspect_source({"requirements.txt": "discord.py\n", "bot.py": "import discord\nclient = discord.Client()\nclient.run('x')\n"})
    assert worker.plan.kind == "background" and worker.hints["worker"]
    unsure = inspect_source({"main.py": "print('hello')\n"})
    assert "kind" in asked(unsure) and unsure.confidence < 0.8
    assert inspect_source({"main.py": "print('hello')\n"}, kind="background").plan.kind == "background"
    tool = inspect_source({"package.json": '{"name": "@a/shrink", "bin": "./cli.js"}', "cli.js": "#!/usr/bin/env node\nconsole.log(process.argv)"})
    assert tool.plan.kind == "command" and tool.plan.argv == ["node", "cli.js"] and tool.hints["programs"] == [{"name": "shrink", "target": "cli.js"}]
    assert tool.plan.restart.when == "never"


def test_several_go_programs_are_offered_with_the_server_first():
    files = {"go.mod": "module a.example/x/v2\n\ngo 1.24\n", "cmd/cleanup/main.go": 'package main\n\nimport "flag"\n\nfunc main() { flag.Parse() }\n',
             "cmd/server/main.go": 'package main\n\nimport "net/http"\n\nfunc main() { http.ListenAndServe(":9000", nil) }\n'}
    result = inspect_source(files)
    assert result.plan.argv == ["/app/.out/bin/server"] and result.plan.port == 9000 and result.plan.kind == "service"
    choices = asked(result)["start"]["choices"]
    assert len(choices) == 2
    other = inspect_source(files, start=choices[1]["value"])
    assert other.plan.argv == ["/app/.out/bin/cleanup"] and other.plan.kind == "command"


def test_a_library_offers_its_functions():
    result = inspect_source({"pyproject.toml": '[build-system]\nrequires = ["hatchling"]\n[project]\nname = "sums"\n', "src/sums/__init__.py": "from .add import add\n",
                             "src/sums/add.py": 'def add(a: int, b: int = 1) -> int:\n    """Adds two numbers."""\n    return a + b\n\n\ndef _hidden():\n    pass\n'})
    assert result.plan is None and result.draft["build_image"] and result.draft["fetch"]
    assert result.hints["library"]["functions"] == [{"module": "sums.add", "name": "add", "about": "Adds two numbers.", "parameters": [
        {"name": "a", "type": "int", "required": True}, {"name": "b", "type": "int", "required": False}]}]
    assert asked(result)["functions"]["choices"][0]["value"] == "sums.add:add"


def test_saved_files_get_a_data_folder():
    result = inspect_source({"main.py": 'import os, sqlite3\nfrom fastapi import FastAPI\napp = FastAPI()\nsqlite3.connect(os.environ["DATA_DIR"] + "/a.db")\n', "requirements.txt": "fastapi"})
    assert result.plan.data_path == "/data" and result.plan.environment["DATA_DIR"] == "/data"
    assert "/data" in " ".join(result.explain)


def test_known_system_packages_are_added():
    assert "libpq-dev" in inspect_source({"requirements.txt": "psycopg2==2.9\nflask", "app.py": "from flask import Flask\napp = Flask(__name__)"}).plan.system_packages


def test_other_package_servers_are_named():
    lock = json.dumps({"packages": {"node_modules/a": {"resolved": "https://packages.other.dev/a.tgz"}, "node_modules/b": {"resolved": "https://registry.npmjs.org/b.tgz"}}})
    result = inspect_source({"package.json": '{"scripts": {"start": "node a.js"}, "dependencies": {"a": "1", "b": "1"}}', "a.js": "", "package-lock.json": lock})
    assert [item["value"] for item in asked(result)["build_hosts"]["choices"]] == ["packages.other.dev"]
    assert "packages.other.dev" not in result.plan.build_hosts


# ---- several parts in one repository


MONOREPO = {
    "README.md": "# Shop", "services/api/requirements.txt": "fastapi\n", "services/api/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
    "services/web/package.json": '{"scripts": {"start": "node server.js"}}', "services/web/server.js": "require('http').createServer().listen(process.env.PORT)",
    "services/web/node_modules/x/package.json": "{}", "examples/old/go.mod": "module old\n",
}


def test_parts_of_a_repository_are_found_and_offered():
    result = inspect_source(MONOREPO)
    assert {item["root"] for item in result.projects} == {"services/api", "services/web"}
    assert {item["value"] for item in asked(result)["root"]["choices"]} == {"services/api", "services/web"}
    assert result.confidence <= 0.5 and result.plan.root in {"services/api", "services/web"}
    chosen = inspect_source(MONOREPO, root="services/web")
    assert chosen.language == "node" and chosen.plan.root == "services/web" and "root" not in asked(chosen)
    assert "services/web" in " ".join(chosen.explain)
    with pytest.raises(PlatformValidationError):
        inspect_source(MONOREPO, root="../elsewhere")


def test_a_part_uses_the_lock_file_of_its_workspace():
    files = {"package.json": '{"workspaces": ["apps/*"]}', "package-lock.json": "{}", "apps/web/package.json": '{"dependencies": {"hono": "4"}}', "apps/web/index.js": ""}
    assert inspect_source(files, root="apps/web").hints["package_tool"] == "npm"
    files["package.json"] = "{}"
    assert inspect_source(files, root="apps/web").hints["package_tool"] == "npm-unlocked"


# ---- container files


def test_a_container_file_is_an_alternative_and_the_last_way():
    both = inspect_source({**project("python"), "Dockerfile": "FROM python:3.13-slim\nEXPOSE 8000\nCMD [\"python\", \"main.py\"]\n"})
    assert both.language == "python"
    offered = next(item for item in both.alternatives if item["kind"] == "containerfile")
    assert offered["plan"]["containerfile"] == "Dockerfile" and offered["plan"]["port"] == 8000
    only = {"Containerfile": "ARG V=3\nFROM alpine:$V AS build\nRUN make\nFROM scratch\nCOPY --from=build /a /a\nEXPOSE 9000\n", "main.zig": ""}
    result = inspect_source(only)
    assert result.language == "container" and result.plan.mode == "containerfile" and result.plan.port == 9000
    assert "pypi.org" in result.plan.build_hosts and "container file" in " ".join(explain_plan(result.plan))
    assert inspect_source({**only, "Containerfile": "FROM registry.example.com/a:1\n"}).plan is None
    assert inspect_source({**project("go"), "Dockerfile": "FROM golang:1.26\nEXPOSE 8080\n"}, language="container").plan.mode == "containerfile"


@pytest.mark.parametrize(("copies", "root", "name"), [("COPY src /src", "api", "Dockerfile"), ("COPY shared /shared", ".", "api/Dockerfile")])
def test_the_folder_of_a_container_file_in_a_part(copies: str, root: str, name: str):
    files = {"shared/a.zig": "", "api/src/main.zig": "", "api/Dockerfile": f"FROM debian:12\n{copies}\nEXPOSE 8080\n"}
    plan = inspect_source(files, root="api", language="container").plan
    assert (plan.root, plan.containerfile) == (root, name)


def test_an_unknown_project_asks_for_its_language():
    result = inspect_source({"notes.txt": "hello"})
    assert result.plan is None and "python" in {item["value"] for item in asked(result)["language"]["choices"]}
    with pytest.raises(PlatformValidationError):
        inspect_source({})
    with pytest.raises(PlatformValidationError):
        inspect_source({"a": ""}, language="cobol")


def test_broken_project_files_do_not_stop_the_look():
    for name in ("package.json", "pyproject.toml", "Cargo.toml", "composer.json", "setup.py", "setup.cfg", "Pipfile"):
        assert inspect_source({name: b"\xff\x00 {[ = broken", "main.py": "print(1)"}) is not None


# ---- archives


def packed(*entries: tuple[str, bytes | None, dict]) -> bytes:
    target = io.BytesIO()
    with tarfile.open(fileobj=target, mode="w:gz") as archive:
        for name, body, more in entries:
            item = tarfile.TarInfo(name)
            item.size = len(body or b"")
            for key, value in more.items():
                setattr(item, key, value)
            archive.addfile(item, io.BytesIO(body or b""))
    return target.getvalue()


def test_archives_are_equal_for_equal_files_and_come_back():
    files = {"b.txt": "ü", "a/run.sh": "#!/bin/sh\n", "a/image.bin": b"\x00\xff"}
    first = archive_from_files(files)
    assert first == archive_from_files(dict(reversed(files.items())))
    assert files_from_archive(first) == {name: body.encode() if isinstance(body, str) else body for name, body in files.items()}
    with pytest.raises(PlatformValidationError):
        archive_from_files({"../a": "x"})


def test_an_archive_from_a_code_site_loses_its_top_folder(tmp_path: Path):
    path = tmp_path / "source.tar.gz"
    path.write_bytes(packed(("shop-1a2b/", None, {"type": tarfile.DIRTYPE}), ("shop-1a2b/main.py", b"print(1)", {})))
    assert files_from_archive(path) == {"main.py": b"print(1)"}
    assert inspect_archive(path).language == "python"
    assert inspect_archive(path, kind="background").plan.kind == "background"


@pytest.mark.parametrize("body", [
    b"not an archive", gzip.compress(b"also not"), packed(), packed(("../main.py", b"x", {})), packed(("/main.py", b"x", {})), packed(("a//b.py", b"x", {})),
    packed(("a\\b.py", b"x", {})), packed(("main.py", b"x", {}), ("main.py", b"y", {})), packed(("main.py", None, {"type": tarfile.SYMTYPE, "linkname": "/etc/passwd"})),
    packed(("main.py", None, {"type": tarfile.LNKTYPE, "linkname": "other"})), packed(("main.py", None, {"type": tarfile.FIFOTYPE})),
    packed(("main.py", b"print(1)" * 5000, {}))[:-40],
])
def test_bad_archives_are_refused(body: bytes, tmp_path: Path):
    path = tmp_path / "bad.tar.gz"
    path.write_bytes(body)
    with pytest.raises(PlatformValidationError):
        inspect_archive(path)
    assert [item.name for item in tmp_path.iterdir()] == ["bad.tar.gz"]


def test_archives_have_limits(monkeypatch: pytest.MonkeyPatch):
    many = archive_from_files({f"f{number}.py": "x = 1\n" for number in range(20)})
    monkeypatch.setattr(app_setup, "_limits", lambda: (1_000_000, 1_000_000, 10, 1_000_000))
    with pytest.raises(PlatformValidationError, match="at most 10 files"):
        inspect_archive(many)
    monkeypatch.setattr(app_setup, "_limits", lambda: (1_000_000, 10_000_000, 100, 100_000))
    with pytest.raises(PlatformValidationError, match="unpacked"):
        inspect_archive(archive_from_files({"a.py": "0" * 5_000_000}))
    with pytest.raises(PlatformValidationError, match="together"):
        files_from_archive(archive_from_files({"a.py": "0" * 5000}), most_bytes=1000)


@pytest.mark.parametrize(("files", "language"), [
    ({"requirements.txt": "gunicorn\nshop\n", "Procfile": "web: gunicorn --config gunicorn.conf.py shop.wsgi\n", "shop/wsgi.py": "application = 1\n"}, "python"),
    ({"Gemfile": "gem 'puma'\n", "Gemfile.lock": "GEM\n", "Procfile": "web: bundle exec puma -C config/puma.rb\n", "config.ru": "run 1\n"}, "ruby"),
])
def test_the_web_line_of_a_procfile_is_a_web_service(files, language):
    seen = inspect_source(files)
    assert seen.language == language and seen.plan.kind == "service" and seen.plan.health, seen.to_dict()
    assert not any(question["id"] == "kind" for question in seen.questions)


def test_django_and_rails_get_what_they_need_to_open():
    django = inspect_source({"requirements.txt": "django\ngunicorn\n", "manage.py": "import django\n", "shop/wsgi.py": "application = 1\n", "shop/settings.py": "STATIC_ROOT = 'static'\n"})
    assert any("collectstatic" in " ".join(step.argv) and step.optional for step in django.plan.build)
    rails = inspect_source({"Gemfile": "gem 'rails'\ngem 'puma'\n", "Gemfile.lock": "GEM\n", "config/application.rb": "require 'rails'\n", "config.ru": "run 1\n"})
    assert "SECRET_KEY_BASE" in rails.plan.argv[-1] and rails.plan.argv[-1].endswith("--pid /tmp/server.pid") and "{port}" not in rails.plan.argv[-1]
