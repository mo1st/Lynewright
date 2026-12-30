"""Looks at the files of a project and writes the plan to build and run it.

Nothing of the project is started here, and an archive is never unpacked to disk: files are only read,
within fixed limits. The languages are data in ``app/resources/app_recipes`` (see the README there), so
this module knows how to read a recipe and the usual project files, but no build command.

The answer is a proposal. A person reads it in plain words (``explain``), answers what could not be
decided (``questions``) and approves the exact plan before anything is built.
"""
from __future__ import annotations

import ast
import configparser
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
import gzip
import hashlib
import io
from itertools import islice
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tarfile
import tomllib
from typing import Any

from pydantic import ValidationError
import yaml

from execution_contracts import apps as contract
from execution_contracts.apps import AppPlan, AppRecipe, AppRecipeVariant, AppStep
from execution_contracts.models import canonical_json, validate_relative_path

from app.services.platform_services import PlatformValidationError

RECIPE_FOLDER = Path(__file__).resolve().parents[1] / "resources" / "app_recipes"
RECIPE_SETTING, REGISTRY_SETTING = "LYNEWRIGHT_APP_RECIPES_DIR", "LYNEWRIGHT_APP_REGISTRIES"
SYSTEM_PACKAGES_FORMAT = "lynewright-system-packages/1"
REGISTRIES = ("docker.io", "ghcr.io", "quay.io", "mcr.microsoft.com", "public.ecr.aws")
# A container file belongs to no recipe. The plan still needs a hash, so it names this fixed one.
CONTAINERFILE_SHA256 = hashlib.sha256(b"lynewright-containerfile/1").hexdigest()
CONTAINERFILE_HOSTS = (
    "deb.debian.org", "security.debian.org", "archive.ubuntu.com", "security.ubuntu.com", "ports.ubuntu.com",
    "dl-cdn.alpinelinux.org", "pypi.org", "files.pythonhosted.org", "registry.npmjs.org", "registry.yarnpkg.com",
    "proxy.golang.org", "sum.golang.org", "storage.googleapis.com", "index.crates.io", "static.crates.io",
    "repo.maven.apache.org", "repo1.maven.org", "plugins.gradle.org", "plugins-artifacts.gradle.org",
    "services.gradle.org", "rubygems.org", "index.rubygems.org", "repo.packagist.org", "getcomposer.org", "api.nuget.org",
)

MAX_RECIPE_BYTES = 256_000
MAX_TEXT_BYTES = 512_000          # a larger file is known by its name only
MAX_KEPT_BYTES = 48_000_000
MAX_SCANNED_FILES, MAX_SCANNED_BYTES = 1500, 6_000_000
MAX_PROJECTS, MAX_CHOICES, MAX_FUNCTIONS = 24, 12, 60
MAX_FACT_CHARS, MAX_READ_MANIFESTS = 2_000, 300

_PLACEHOLDER = re.compile(r"\{(port|file|module|version|[a-z][a-z0-9_]{0,30}|[1-9])\}")
_SIDE_FOLDERS = frozenset({
    ".git", ".github", ".gitlab", ".vscode", ".idea", ".venv", "venv", "env", "__pycache__", "node_modules", "bower_components",
    "vendor", "site-packages", "test", "tests", "__tests__", "spec", "specs", "testdata", "fixtures", "example", "examples",
    "sample", "samples", "demo", "demos", "docs", "doc", "benchmark", "benchmarks", "e2e", "target", "dist", "build", "out",
    "bin", "obj", ".next", ".nuxt", ".yarn", ".lw", "migrations",
})
_CODE_SUFFIXES = (
    ".py", ".js", ".mjs", ".cjs", ".ts", ".mts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt", ".rb", ".ru", ".php", ".cs", ".fs", ".vb",
)

# What the text of a program shows about it. These say what it is, never how it is built.
_WEB = re.compile(
    r"\b(?:FastAPI|Flask|Starlette|Litestar|Quart|Sanic|Bottle)\(|uvicorn\.run\(|web\.run_app\(|\bHTTPServer\(|serve_forever\(|make_server\("
    r"|\.listen\(|\bcreateServer\(|\bBun\.serve\(|\bDeno\.serve\(|\bserve\(\{|\bfetch:\s*app\.fetch|export default \{[^}]{0,400}\bport\b"
    r"|ListenAndServe|\bhttp\.Serve\(|\bgin\.(?:Default|New)\(|\becho\.New\(|\bfiber\.New\(|\bchi\.NewRouter\("
    r"|TcpListener::bind|HttpServer::new|\bServer::http\(|\baxum::serve|\brocket::build|#\[launch\]|\bwarp::serve"
    r"|\bHttpServer\.create\(|\bJavalin\.create\(|\bMicronaut\.run\(|\bnew ServerSocket\(|\bembeddedServer\("
    r"|\bWEBrick\b|\bTCPServer\b|require ['\"]sinatra['\"]"
    r"|WebApplication\.Create|\.MapGet\(|UseKestrel|\bstreamlit\b|\bgradio\b")
_WORKER = re.compile(
    r"while True:|while\s*\(true\)|\bsetInterval\(|\bnode-cron\b|\bschedule\.every\b|apscheduler|\bcelery\b|run_polling\(|infinity_polling\("
    r"|\bdiscord(?:\.js)?\b|\btelegram|\bbullmq\b|\bkafka|\bamqp|\bpika\b|time\.NewTicker\(|BackgroundService|AddHostedService"
    r"|tokio::time::interval|\bsidekiq\b", re.I)
_COMMAND = re.compile(
    r"\bargparse\b|\bimport click\b|\btyper\b|sys\.argv|process\.argv|\bcommander\b|\byargs\b|flag\.Parse\(|spf13/cobra|\bclap\b"
    r"|env::args\(|\bOptionParser\b|\bARGV\b|\bpicocli\b|System\.CommandLine|args\.length|args\.Length|\$argv\b|getopt\(")
_PORT_SETTING = re.compile(r"""(?:env(?:iron)?\b[^\n]{0,40}|Getenv\(|getenv\(|GetEnvironmentVariable\(|env::var(?:_os)?\()\W{0,6}PORT\b""")
_FIXED_PORT = re.compile(
    r"""(?:\.listen\(\s*|\bport\s*[:=]\s*|ListenAndServe\w{0,20}\(\s*"[^":]{0,200}:|TcpListener::bind\(\s*"[^":]{0,200}:|\.bind\(\s*\(?"[^":]{0,200}"?[:,]\s*"""
    r"""|\.Run\(\s*"[^"]{0,200}:|InetSocketAddress\(\s*(?:"[^"]{0,200}",\s*)?|HTTPServer\(\s*\([^,]{0,200},\s*)(\d{2,5})\b""", re.I)
_OWN_ADDRESS_ONLY = re.compile(
    r"""(?:\.listen\([^)\n]{0,200}|ListenAndServe\w{0,20}\(\s*|::bind\(\s*|\bhost\s*[:=]\s*|\.Run\(\s*)["'](?:https?://)?(?:127\.0\.0\.1|localhost)\b""", re.I)
_HEALTH = re.compile(r"""["'](/(?:api/|_)?(?:healthz?|health[-_]?check|livez|readyz|ping))["']""")
_OWN_DESCRIPTION = re.compile(r"""["'](/(?:[a-z0-9_-]+/){0,3}openapi\.json)["']""", re.I)
_KEEPS_DATA = re.compile(r"\bsqlite3?\b|better-sqlite3|\bmulter\b|\bshelve\.open\(|\btinydb\b|\bbbolt\b|\brusqlite\b", re.I)
_DATA_SETTING = re.compile(r"\b(DATA_DIR|DATA_FOLDER|DATA_PATH|STORAGE_DIR|STORAGE_PATH|UPLOAD_DIR|UPLOAD_FOLDER)\b")
_READS_SETTING = re.compile(
    r"""(?:os\.environ(?:\.get\(|\[)|os\.getenv\(|process\.env\[|\bENV(?:\.fetch\(|\[)|os\.(?:Getenv|LookupEnv)\(|\bgetenv\("""
    r"""|env::var(?:_os)?\(|\benv!\(|GetEnvironmentVariable\(|Deno\.env\.get\()\s*["']([A-Z][A-Z0-9_]{1,79})["']"""
    r"""|(?:process|Bun|import\.meta)\.env\.([A-Z][A-Z0-9_]{1,79})\b""")
_USUAL_SETTINGS = frozenset({
    "PORT", "HOST", "HOSTNAME", "HOME", "PATH", "USER", "PWD", "TZ", "LANG", "DEBUG", "NODE_ENV", "RACK_ENV", "RAILS_ENV", "CI",
    "ENV", "ENVIRONMENT", "LOG_LEVEL", "TMPDIR", "TERM", "SHELL", "BASE_URL", "PROD", "DEV", "MODE", "SSR", "APPDATA",
})
_SECRET = re.compile(r"PASS|PRIVATE|_PAT$|DSN|DATABASE_URL|REDIS_URL|MONGO\w*_UR[IL]|CONNECTION_STRING|SIGNATURE|WEBHOOK")
_ADDRESS = re.compile(r"\bhttps?://([a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+)(?=[/:\"'`?#\s)]|$)", re.I)
_NOT_REACHED = re.compile(
    r"(?:^|\.)(?:w3\.org|schema\.org|json-schema\.org|example\.(?:com|org|net)|localhost|local|test|apache\.org|mozilla\.org|opensource\.org"
    r"|microsoft\.com/xaml|swagger\.io|openapis\.org|spdx\.org)$|^\d+\.\d+\.\d+\.\d+$")
_DATABASES = {
    "psycopg", "psycopg2", "psycopg2-binary", "asyncpg", "mysqlclient", "pymysql", "aiomysql", "pymongo", "motor", "redis",
    "pg", "postgres", "mysql", "mysql2", "mongodb", "mongoose", "ioredis", "github.com/lib/pq", "github.com/jackc/pgx/v5",
    "github.com/go-sql-driver/mysql", "tokio-postgres", "org.postgresql:postgresql", "com.mysql:mysql-connector-j",
    "npgsql", "npgsql.entityframeworkcore.postgresql", "predis/predis",
}
_MCP = {
    "mcp", "fastmcp", "@modelcontextprotocol/sdk", "github.com/modelcontextprotocol/go-sdk", "github.com/mark3labs/mcp-go", "rmcp",
    "modelcontextprotocol", "io.modelcontextprotocol.sdk:mcp",
}
_MCP_WEB = re.compile(r"streamable|StreamableHTTP|http_app\(|transport\s*=\s*[\"'](?:http|sse)|SSEServer|MapMcp", re.I)
# Libraries that publish a description of the web interface, and where.
_DESCRIPTIONS = {
    "fastapi": "/openapi.json", "@fastify/swagger": "/documentation/json", "swashbuckle.aspnetcore": "/swagger/v1/swagger.json",
    "org.springdoc:springdoc-openapi-starter-webmvc-ui": "/v3/api-docs", "org.springdoc:springdoc-openapi-starter-webmvc-api": "/v3/api-docs",
}
_FRAMEWORKS = {
    "fastapi": "FastAPI", "flask": "Flask", "django": "Django", "starlette": "Starlette", "streamlit": "Streamlit", "gradio": "Gradio",
    "express": "Express", "fastify": "Fastify", "next": "Next.js", "nuxt": "Nuxt", "vite": "Vite", "react": "React", "vue": "Vue",
    "svelte": "Svelte", "@nestjs/core": "NestJS", "hono": "Hono", "koa": "Koa", "@angular/core": "Angular", "astro": "Astro",
    "github.com/gin-gonic/gin": "Gin", "github.com/labstack/echo/v4": "Echo", "github.com/gofiber/fiber/v2": "Fiber",
    "axum": "Axum", "actix-web": "Actix Web", "rocket": "Rocket", "rails": "Rails", "sinatra": "Sinatra",
    "laravel/framework": "Laravel", "symfony/framework-bundle": "Symfony", "slim/slim": "Slim",
}


# ---- languages


class Recipes(dict[str, AppRecipe]):
    """The languages by id, the most special first, and what was wrong with files that were left out."""

    def __init__(self, items: Iterable[tuple[str, AppRecipe]] = (), *, problems: Iterable[str] = (),
                 system_packages: Mapping[str, Mapping[str, list[str]]] | None = None) -> None:
        super().__init__(items)
        self.problems = list(problems)
        self.system_packages = {key: dict(value) for key, value in (system_packages or {}).items()}


def admitted_registries() -> tuple[str, ...]:
    """Where base images may come from."""
    chosen = [item.strip().lower() for item in re.split(r"[,\s]+", os.getenv(REGISTRY_SETTING, "")) if item.strip()]
    return tuple(dict.fromkeys(chosen)) or REGISTRIES


def full_image_name(name: str) -> str:
    """The name with its registry: ``python:3.13`` becomes ``docker.io/library/python:3.13``."""
    first, slash, _ = name.partition("/")
    if not slash:
        return f"docker.io/library/{name}"
    return name if "." in first or ":" in first or first == "localhost" else f"docker.io/{name}"


def image_admitted(name: str) -> bool:
    return full_image_name(name).partition("/")[0].lower() in admitted_registries()


def recipe_sha256(recipe: AppRecipe) -> str:
    return hashlib.sha256(canonical_json(recipe).encode()).hexdigest()


def _checked_recipe(path: Path) -> AppRecipe:
    if path.stat().st_size > MAX_RECIPE_BYTES:
        raise ValueError("the file is too large")
    recipe = AppRecipe.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    images = {recipe.build_image, recipe.run_image}
    for number, version in recipe.versions.items():
        if not re.fullmatch(r"\d+(?:\.\d+){0,2}", number):
            raise ValueError(f"the version {number} is not a number like 3.13")
        images |= {version[key] for key in ("build_image", "run_image") if key in version}
    if recipe.versions and recipe.default_version not in recipe.versions:
        raise ValueError("default_version is not one of the versions")
    for image in sorted(images):
        if not re.fullmatch(contract.IMAGE, image) or not image_admitted(image):
            raise ValueError(f"the image {image} is not from a registry that is allowed here")
    for pattern in recipe.version_files.values():
        if re.compile(pattern.removeprefix(">= "), re.M).groups < 1:
            raise ValueError("a version pattern needs one group in brackets")
    for start in recipe.starts:
        re.compile(_text_rule(start.when_text)[1], re.M)
    if recipe.variants[-1].when_files:
        ids = {name for variant in recipe.variants for name in variant.when_files}
        if not set(recipe.detect_files) <= ids:
            raise ValueError("the last variant must fit every project, so leave its when_files empty")
    return recipe


def load_recipes(folder: str | Path | None = None) -> Recipes:
    """Bundled languages and those of the owner. A file with a mistake is reported and skipped."""
    own = folder if folder is not None else os.getenv(RECIPE_SETTING, "").strip()
    found: dict[str, AppRecipe] = {}
    problems: list[str] = []
    packages: dict[str, dict[str, list[str]]] = {}
    for place in [RECIPE_FOLDER, *([Path(own)] if own else [])]:
        if not place.is_dir():
            problems.append(f"The folder for languages {place.name} does not exist.")
            continue
        for path in sorted([*place.glob("*.yaml"), *place.glob("*.yml")]):
            try:
                if path.name.startswith("_"):
                    data = yaml.safe_load(path.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and data.get("format") == SYSTEM_PACKAGES_FORMAT:
                        for language, names in (data.get("packages") or {}).items():
                            packages.setdefault(str(language), {}).update({str(key).lower(): list(value) for key, value in names.items()})
                    continue
                recipe = _checked_recipe(path)
                found[recipe.id] = recipe  # a file of the owner replaces the bundled one with the same id
            except ValidationError as exc:
                first = exc.errors()[0]
                where = ".".join(str(part) for part in first["loc"])
                problems.append(f"{path.name} is left out: {where or 'file'}: {first['msg']}")
            except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError, re.error) as exc:
                problems.append(f"{path.name} is left out: {str(exc).splitlines()[0][:300]}")
    ordered = sorted(found.values(), key=lambda item: (-item.priority, item.name.lower()))
    return Recipes(((item.id, item) for item in ordered), problems=problems, system_packages=packages)


# ---- versions


def _numbers(text: str) -> tuple[int, ...]:
    return tuple(int(part[:9]) for part in re.findall(r"\d+", text)[:3])


def _next(numbers: tuple[int, ...]) -> tuple[int, ...]:
    return (*numbers[:-1], numbers[-1] + 1)


def _full(numbers: tuple[int, ...]) -> tuple[int, int, int]:
    first, second, third = (*numbers, 0, 0, 0)[:3]
    return first, second, third


def version_fits(version: str, wanted: str) -> bool:
    """Whether some release of ``version`` (3.13, 24) is meant by ``wanted`` (>=3.11,<4 or ^22 or 3.13.2)."""
    low, high = _full(_numbers(version)), _full(_next(_numbers(version)))
    for choice in re.split(r"\|\|?", " ".join(wanted.split())):
        least, below = (0, 0, 0), (10**9, 0, 0)
        choice = re.sub(r"(?<!\S)(\S+) - (\S+)", r">=\1 <=\2", choice.strip())
        for sign, text in re.findall(r"(~=|~>|===?|!=|>=|<=|>|<|\^|~|=)?\s*v?(\d+(?:\.(?:\d+|[xX*]))*)", choice):
            numbers = _numbers(text)
            if sign == "!=":
                continue
            if sign in {"<", "<="}:
                below = min(below, _full(numbers if sign == "<" else _next(numbers)))
                continue
            least = max(least, _full(_next(numbers) if sign == ">" else numbers))
            if sign == "^":
                below = min(below, _full(_next(numbers[:1])))
            elif sign in {"~=", "~>"}:
                below = min(below, _full(_next(numbers[:-1] or numbers)))
            elif sign == "~":
                below = min(below, _full(_next(numbers[:2])))
            elif sign not in {">", ">="}:
                below = min(below, _full(_next(numbers)))
        if max(low, least) < min(high, below):
            return True
    return False


# ---- reading files


def _side(name: str) -> bool:
    """Tests, examples and packages of others. Below src the names are parts of the program, like src/main/java/com/example."""
    folders = name.split("/")[:-1]
    if "src" in folders:
        folders = folders[:folders.index("src")]
    return any(part.lower() in _SIDE_FOLDERS for part in folders)


def _pattern(glob: str) -> re.Pattern[str]:
    text = "".join({"**/": r"(?:[^/]+/)*", "*": r"[^/]*", "?": r"[^/]"}.get(part, re.escape(part))
                   for part in re.split(r"(\*\*/|\*|\?)", glob))
    return re.compile(text)


_EMPTY_LINES, _LONG_GAP = re.compile(r"\n\s*\n"), re.compile(r"(?<!\s)\s{100,}")


def _tidy(text: str) -> str:
    """The text without empty lines and very long gaps.

    The patterns here and in the recipes look past blanks (``^\\s*``). With this the time they need grows with the
    size of a file and not with its square, whatever the file holds.
    """
    text = _EMPTY_LINES.sub("\n", text.replace("\r\n", "\n").removeprefix("\ufeff"))
    return _LONG_GAP.sub(lambda gap: ("\n" if "\n" in gap[0] else "") + gap[0].rpartition("\n")[2][-99:], text)


def _without_comments(text: str) -> str:
    """XML without its comments. A comment that never ends takes the rest with it."""
    parts = []
    begin = 0
    while (found := text.find("<!--", begin)) >= 0:
        parts.append(text[begin:found])
        end = text.find("-->", found + 4)
        if end < 0:
            return "".join(parts)
        begin = end + 3
    return "".join([*parts, text[begin:]])


class _View:
    """The files below one folder, with names as seen from there."""

    def __init__(self, files: Mapping[str, str | bytes], root: str = ".") -> None:
        self.files, self.root = files, root
        start = "" if root == "." else root + "/"
        names = [name[len(start):] for name in files if name.startswith(start)]
        self.names = sorted(names, key=lambda name: (name.count("/"), name))
        self.main_names = [name for name in self.names if not _side(name)]
        self._start = start
        self._texts: dict[str, str] = {}
        self._facts: dict[str, list[str]] | None = None
        self._shown: dict[tuple[str, str], bool] = {}
        self._folders: set[str] | None = None

    def has(self, name: str) -> bool:
        return self._start + name in self.files

    def has_folder(self, name: str) -> bool:
        if self._folders is None:
            self._folders = {path[:match.start()] for path in self.names for match in re.finditer("/", path)}
        return name in self._folders

    def text(self, name: str) -> str:
        if name.startswith("@"):
            return "\n".join(self.facts().get(name[1:], []))
        if name not in self._texts:
            self._texts[name] = self.long_text(name, MAX_TEXT_BYTES)
        return self._texts[name]

    def long_text(self, name: str, most: int = MAX_TEXT_BYTES * 4) -> str:
        body = self.files.get(self._start + name, "")
        if len(body) > most:
            return ""
        return _tidy(body.decode("utf-8", "replace") if isinstance(body, bytes) else body)

    def match(self, globs: str) -> list[str]:
        """The files that fit, in the order of the patterns. ``**`` leaves out tests, examples and packages of others."""
        result: dict[str, None] = {}
        for glob in globs.split("|"):
            if glob.startswith("@"):
                found = [glob] if self.text(glob) else []
            elif "*" not in glob and "?" not in glob:
                found = [glob] if self.has(glob) else []
            else:
                pattern = _pattern(glob)
                found = [name for name in (self.main_names if "**" in glob else self.names) if pattern.fullmatch(name)]
            result |= dict.fromkeys(found)
        return list(result)

    def code(self, folder: str = "") -> Iterator[tuple[str, str]]:
        left, files = MAX_SCANNED_BYTES, 0
        for name in self.main_names:
            if not name.endswith(_CODE_SUFFIXES) or not name.startswith(folder) or re.search(r"[._]test\.|\.spec\.|\.d\.ts$|\.min\.js$|^test_|/test_", name):
                continue
            text = self.text(name)
            left, files = left - len(text), files + 1
            if left < 0 or files > MAX_SCANNED_FILES:
                return
            yield name, text

    def shows(self, pattern: re.Pattern[str], folder: str = "") -> bool:
        key = (pattern.pattern, folder)
        if key not in self._shown:
            self._shown[key] = any(pattern.search(text) for _, text in self.code(folder))
        return self._shown[key]

    def facts(self) -> dict[str, list[str]]:
        """What the usual project files say, as lines that recipes can search: depends, scripts, programs, main, alone."""
        if self._facts is None:
            found: dict[str, dict[str, None]] = {"depends": {}, "scripts": {}, "programs": {}, "main": {}, "alone": {}}
            readable, files = True, 0
            for name in self.main_names:
                reader = next((read for pattern, read in _READERS if re.fullmatch(pattern, name)), None)
                if reader is None:
                    continue
                files += 1
                if files > MAX_READ_MANIFESTS:
                    readable = False
                    break
                try:
                    for kind, values in reader(self, name).items():
                        found[kind] |= dict.fromkeys(_tidy(value) for value in values if value and len(value) <= MAX_FACT_CHARS)
                except (ValueError, TypeError, AttributeError, KeyError, SyntaxError, RecursionError, MemoryError, configparser.Error):
                    readable = False  # a mistake in a file leaves the rest usable
            self._facts = {kind: list(values) for kind, values in found.items()}
            if readable and not _wants_packages(self):
                self._facts["alone"] = ["yes"]
        return self._facts

    @property
    def depends(self) -> set[str]:
        return set(self.facts()["depends"])


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _python_names(lines: Iterable[Any]) -> list[str]:
    names = (re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", str(line)) for line in lines)
    return [re.sub(r"[_.]+", "-", match[1]).lower() for match in names if match]


def _read_requirements(view: _View, name: str) -> dict[str, list[str]]:
    return {"depends": _python_names(line for line in view.text(name).splitlines() if not line.lstrip().startswith(("#", "-")))}


def _read_pyproject(view: _View, name: str) -> dict[str, list[str]]:
    data = tomllib.loads(view.text(name))
    project, poetry = _mapping(data.get("project")), _mapping(_mapping(data.get("tool")).get("poetry"))
    scripts = {**_mapping(poetry.get("scripts")), **_mapping(project.get("scripts"))}
    return {"depends": _python_names([*project.get("dependencies", []), *_mapping(poetry.get("dependencies"))]),
            "programs": [f"{key} {value}" for key, value in scripts.items() if isinstance(value, str)] if name == "pyproject.toml" else []}


def _read_pipfile(view: _View, name: str) -> dict[str, list[str]]:
    return {"depends": _python_names(_mapping(tomllib.loads(view.text(name)).get("packages")))}


def _read_setup_cfg(view: _View, name: str) -> dict[str, list[str]]:
    old = configparser.ConfigParser(interpolation=None)
    old.read_string(view.text(name))
    lines = old.get("options.entry_points", "console_scripts", fallback="").splitlines()
    return {"depends": _python_names(old.get("options", "install_requires", fallback="").splitlines()),
            "programs": [" ".join(part.strip() for part in line.split("=", 1)) for line in lines if "=" in line]}


def _read_setup_py(view: _View, name: str) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {"depends": [], "programs": []}
    for node in ast.walk(ast.parse(view.text(name))):
        if isinstance(node, ast.keyword) and node.arg in {"install_requires", "entry_points"}:
            try:
                value = ast.literal_eval(node.value)
            except ValueError:
                continue
            if node.arg == "install_requires":
                result["depends"] += _python_names(value)
            else:
                result["programs"] += [" ".join(part.strip() for part in line.split("=", 1)) for line in _mapping(value).get("console_scripts", [])]
    return result


def _read_package_json(view: _View, name: str) -> dict[str, list[str]]:
    data = _mapping(json.loads(view.text(name)))
    depends = [key.lower() for part in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies") for key in _mapping(data.get(part))]
    if name != "package.json":
        return {}
    programs = data.get("bin") or {}
    if isinstance(programs, str):
        programs = {str(data.get("name") or "program").rpartition("/")[2]: programs}
    main = data.get("main")
    return {"depends": depends, "scripts": [f"{key}={value}" for key, value in _mapping(data.get("scripts")).items()],
            "programs": [f"{key} {value.removeprefix('./')}" for key, value in _mapping(programs).items() if isinstance(value, str)],
            "main": [main.removeprefix("./")] if isinstance(main, str) and (view.has(main.removeprefix("./")) or view.has(main.removeprefix("./") + ".js")) else []}


def _read_go(view: _View, name: str) -> dict[str, list[str]]:
    text = view.text(name)
    module = re.search(r"^module\s+\"?([^\s\"]+)", text, re.M)
    parts = [part for part in (module[1] if module else "program").split("/") if not re.fullmatch(r"v\d+", part)]
    programs = []
    for path in view.main_names:
        folder = path.rpartition("/")[0]
        if path.endswith(".go") and not path.endswith("_test.go") and re.search(r"^package main\b", view.text(path), re.M) \
                and re.search(r"^func main\(\)", view.text(path), re.M):
            programs.append(f"{folder.rpartition('/')[2] or parts[-1]} {folder or '.'}")
    return {"depends": [value.lower() for value in re.findall(r"^\s*(?:require\s+)?([a-z0-9.-]+\.[a-z]+/[^\s]+)\s+v\d", text, re.M)], "programs": programs}


def _read_cargo(view: _View, name: str) -> dict[str, list[str]]:
    data = tomllib.loads(view.text(name))
    folder = name.rpartition("/")[0]
    start = folder + "/" if folder else ""
    depends = [str(key).lower() for key in _mapping(data.get("dependencies"))]
    package = _mapping(data.get("package"))
    if not package:
        return {"depends": depends}
    programs = [f"{item['name']} {start}{item.get('path', 'src/main.rs')}" for item in data.get("bin", []) if isinstance(item, dict) and item.get("name")]
    if view.has(f"{start}src/main.rs") and not any(line.endswith(f" {start}src/main.rs") for line in programs):
        programs.insert(0, f"{package.get('name')} {start}src/main.rs")
    known = {line.partition(" ")[2] for line in programs}
    for path in view.names:
        if path.startswith(start + "src/bin/") and path not in known and (match := re.fullmatch(r"([^/]+?)(?:\.rs|/main\.rs)", path[len(start) + 8:])):
            programs.append(f"{match[1]} {path}")
    return {"depends": depends, "programs": programs}


def _read_pom(view: _View, name: str) -> dict[str, list[str]]:
    found = re.findall(r"<dependency>\s*<groupId>([^<]+)</groupId>\s*<artifactId>([^<]+)</artifactId>", _without_comments(view.text(name)))
    return {"depends": [f"{group.strip()}:{artifact.strip()}".lower() for group, artifact in found]}


def _read_gradle(view: _View, name: str) -> dict[str, list[str]]:
    return {"depends": [value.lower() for value in re.findall(r"""["']([\w.-]+:[\w.-]+)(?::[^"']*)?["']""", view.text(name))]}


def _read_dotnet(view: _View, name: str) -> dict[str, list[str]]:
    text = view.text(name)
    depends = [value.lower() for value in re.findall(r"<PackageReference\s[^<>]*Include=\"([^\"]+)\"", text)]
    named = re.search(r"<AssemblyName>\s*([^<$\s][^<$]*)</AssemblyName>", text)
    starts = re.search(r"Sdk=\"Microsoft\.NET\.Sdk\.(?:Web|Worker|BlazorServer)\b|<OutputType>\s*Exe\s*<", text, re.I)
    return {"depends": depends, "programs": [f"{named[1].rstrip() if named else name.rpartition('.')[0]} {name}"] if starts and "/" not in name else []}


def _read_gemfile(view: _View, name: str) -> dict[str, list[str]]:
    return {"depends": [value.lower() for value in re.findall(r"""^\s*gem\s*(?:\(\s*)?["']([^"']+)""", view.text(name), re.M)]}


def _read_gemspec(view: _View, name: str) -> dict[str, list[str]]:
    usual = {"setup", "console", "bundle", "rails", "rake", "dev"}
    return {"depends": [value.lower() for value in re.findall(r"""add_(?:runtime_)?dependency\s*(?:\(\s*)?["']([^"']+)""", view.text(name))],
            "programs": [f"{path.rpartition('/')[2]} {path}" for path in view.names if re.fullmatch(r"(?:exe|bin)/[\w.-]+", path) and path.rpartition("/")[2] not in usual]}


def _read_composer(view: _View, name: str) -> dict[str, list[str]]:
    data = _mapping(json.loads(view.text(name)))
    programs = data.get("bin") or []
    return {"depends": [str(key).lower() for key in _mapping(data.get("require"))],
            "programs": [f"{path.rpartition('/')[2]} {path}" for path in ([programs] if isinstance(programs, str) else programs)]}


_READERS: tuple[tuple[str, Any], ...] = (
    (r"requirements(?:[-_.][\w-]+)?\.(?:txt|in)|requirements/(?:base|prod|production|common)\.txt", _read_requirements),
    (r"pyproject\.toml", _read_pyproject), (r"Pipfile", _read_pipfile), (r"setup\.cfg", _read_setup_cfg), (r"setup\.py", _read_setup_py),
    (r"package\.json", _read_package_json), (r"go\.mod", _read_go), (r"(?:.+/)?Cargo\.toml", _read_cargo), (r"(?:.+/)?pom\.xml", _read_pom),
    (r"(?:.+/)?build\.gradle(?:\.kts)?|gradle/libs\.versions\.toml", _read_gradle), (r"[^/]+\.(?:cs|fs|vb)proj", _read_dotnet),
    (r"Gemfile", _read_gemfile), (r"[^/]+\.gemspec", _read_gemspec), (r"composer\.json", _read_composer),
)


# Any of these signs means that something has to be downloaded. When in doubt the answer is yes: a needless
# download only costs time, a missing one breaks the program.
_PACKAGE_SIGNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (r"requirements[\w.-]*\.(?:txt|in)|requirements/[^/]+\.txt", re.compile(r"^\s*[^\s#]", re.M)),
    (r"pyproject\.toml", re.compile(r"^\s*\[build-system\]|^\s*dynamic\s*=[^\]=]*dependencies", re.M)),
    (r"setup\.py", re.compile(r"")), (r"setup\.cfg", re.compile(r"install_requires")), (r"Pipfile\.lock|poetry\.lock", re.compile(r"")),
    (r"package\.json", re.compile(r'"workspaces"\s*:|"bundle[d]?Dependencies"\s*:')),
    (r"go\.mod", re.compile(r"\brequire\b")), (r"go\.work", re.compile(r"")), (r"(?:.+/)?Cargo\.toml", re.compile(r"dependencies")),
    (r"Gemfile", re.compile(r"^\s*(?:gem|gemspec|eval_gemfile)\b", re.M)), (r"[^/]+\.gemspec", re.compile(r"")),
    (r"[^/]+\.(?:cs|fs|vb)proj", re.compile(r"PackageReference|ProjectReference|<Import\b|Sdk=\"(?!Microsoft\.NET\.Sdk(?:\.Web|\.Worker)?\")")),
    (r"deno\.jsonc?", re.compile(r'"(?:imports|importMap|workspace)"\s*:')), (r"deno\.lock", re.compile(r"https?:|jsr:|npm:")),
)
_REMOTE_IMPORT = re.compile(r"""(?:\bfrom|\bimport)\s*(?:\(\s*)?["'](?:https?:|jsr:|npm:)""")


def _wants_packages(view: _View) -> bool:
    """Whether the project needs anything that is not part of its language."""
    if any(not re.fullmatch(r"php(?:-64bit)?|ext-.+", name) for name in view.facts()["depends"]) or _workspace(view.files, view.root) is not None:
        return True
    for name in view.names:
        if any(re.fullmatch(names, name) and sign.search(view.text(name)) for names, sign in _PACKAGE_SIGNS):
            return True
    parts = view.root.split("/") if view.root != "." else []
    above = ["/".join(parts[:depth]) for depth in range(len(parts) + 1)]
    if any(f"{folder}/{name}".lstrip("/") in view.files for folder in above for name in ("Directory.Build.props", "Directory.Build.targets", "Directory.Packages.props")):
        return True
    return view.shows(_REMOTE_IMPORT)


def _unlisted_imports(view: _View) -> list[str]:
    """Packages that a Python program imports although no file of the project names any package."""
    own = {name.partition("/")[0].removesuffix(".py") for name in view.names} | {name.split("/")[-1].removesuffix(".py") for name in view.names} \
        | {part for name in view.names for part in name.split("/")[:-1]}
    found: dict[str, None] = {}
    for name, text in view.code():
        if not name.endswith(".py"):
            continue
        try:
            nodes = ast.parse(text).body
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            continue
        for node in nodes:
            names = [item.name for item in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) and not node.level else []
            found |= dict.fromkeys(top for item in names if (top := item.partition(".")[0]) and top not in sys.stdlib_module_names and top not in own)
    return list(found)[:MAX_CHOICES]


# ---- finding the language, its version and the start


@dataclass(frozen=True)
class _Start:
    argv: list[str]
    kind: str
    port: int
    environment: dict[str, str]
    file: str
    target: str
    rank: int
    certain: bool       # the kind is known, not guessed
    ours: bool          # the port is given by this start, so it is the right one


@dataclass
class _Candidate:
    recipe: AppRecipe
    root: str
    view: _View
    starts: list[_Start]

    @property
    def score(self) -> float:
        if not self.starts:
            return 0.4 if self.recipe.priority >= 50 else 0.2
        first = self.starts[0]
        return 0.95 if first.certain and first.kind == "service" and self.recipe.priority >= 50 else 0.85 if first.certain else 0.6


def _text_rule(when_text: str) -> tuple[str, str]:
    """``uses:NAME pattern`` also wants the project to depend on NAME."""
    match = re.match(r"uses:(\S+) ?", when_text)
    return (match[1].lower(), when_text[match.end():]) if match else ("", when_text)


def _fill(text: str, values: Mapping[str, str]) -> str:
    return _PLACEHOLDER.sub(lambda match: values.get(match[1], match[0]), text)


def _module(name: str) -> str:
    name = re.sub(r"^(?:.*/)?src/(?:main|jvmMain)/(?:java|kotlin)/", "", name)
    name = re.sub(r"^src/", "", name).rpartition(".")[0]
    return name.replace("/", ".").removesuffix(".__init__")


def _starts(recipe: AppRecipe, view: _View) -> list[_Start]:
    found: list[_Start] = []
    for rank, start in enumerate(recipe.starts):
        needed, pattern = _text_rule(start.when_text)
        if needed and needed not in view.depends:
            continue
        for name in (view.match(start.when_file) if start.when_file else ["."])[:400]:
            matches: list[re.Match[str] | None] = [None]
            if pattern:
                matches = list(islice(re.finditer(pattern, view.text(name), re.M), MAX_CHOICES))
            for match in matches:
                values = {"file": name, "module": _module(name)}
                if match is not None:
                    values |= {str(number): (text or "").strip() for number, text in enumerate(match.groups(), 1)}
                line = ""
                if name.startswith("@") and match is not None:
                    text = view.text(name)
                    line = text[text.rfind("\n", 0, match.start()) + 1:].partition("\n")[0]
                argv = [_fill(word, values) for word in start.argv]
                if any(not word or len(word) > 4096 for word in argv) or any(argv == item.argv for item in found):
                    continue
                # A Procfile says itself which program answers web requests ("web:") and which one only works.
                ours = any("{port}" in word for word in start.argv) or (start.kind == "service" and "{port}" in str(start.environment))
                found.append(_Start(argv, start.kind, start.port, {key: _fill(value, values) for key, value in start.environment.items()},
                                    name, line, rank, start.kind == "background" or ours or start.when_file == "Procfile", ours))
                if len(found) >= MAX_CHOICES:
                    break
    return _sorted_by_signs([_with_kind(item, view) for item in found])


def _own_text(start: _Start, view: _View) -> list[str]:
    """The files that are the start itself: the named file, or the folder of the named program."""
    if not start.file.startswith("@"):
        return [view.text(start.file)]
    target = start.target.partition(" ")[2].partition(":")[0]
    if view.has(target) and not target.endswith("proj"):
        return [view.text(target)]
    if start.file == "@programs" and target not in {"", "."} and any(name.startswith(target + "/") for name in view.names):
        return [text for name, text in view.code() if name.rpartition("/")[0] == target]
    return []


def _with_kind(start: _Start, view: _View) -> _Start:
    if start.certain:
        return start
    own = "\n".join(_own_text(start, view))
    # For a command only its own text counts, when there is some: a library beside it may well open a port.
    web = bool(_WEB.search(own)) if own else view.shows(_WEB)
    web = web or (start.kind == "service" and view.shows(_WEB)) or bool(re.search(r"\.Sdk\.Web\b", view.text(start.target.partition(" ")[2])))
    if not web and start.kind == "command" and own and not _COMMAND.search(own):
        web = view.shows(_WEB)
    kind, certain = start.kind, True
    if web:
        kind = "service"
    elif start.kind == "service":
        text = own or "\n".join(text for _, text in view.code())
        kind = "command" if _COMMAND.search(text) else "background" if _WORKER.search(text) else "command"
        certain = bool(_COMMAND.search(text) or _WORKER.search(text))
    elif not (own and _COMMAND.search(own)) and view.shows(_WORKER) and not view.shows(_COMMAND):
        kind = "background"
    return _Start(start.argv, kind, start.port, start.environment, start.file, start.target, start.rank, certain, start.ours)


def _sorted_by_signs(starts: list[_Start]) -> list[_Start]:
    """Among programs that one rule found, a server comes first; otherwise the order of the recipe counts."""
    return sorted(starts, key=lambda item: (item.rank, item.kind != "service", not re.search(r"server|serve|api|web|app", item.target)))


def _workspace(files: Mapping[str, str | bytes], root: str) -> str | None:
    """The folder above that manages this one together with others and keeps their lock file."""
    signs = (("package.json", r'"workspaces"\s*:'), ("pnpm-workspace.yaml", ""), ("go.work", ""), ("Cargo.toml", r"^\[workspace\]"),
             ("pyproject.toml", r"^\[tool\.uv\.workspace\]"))
    parts = [] if root == "." else root.split("/")
    for depth in range(len(parts) - 1, -1, -1):
        folder = "/".join(parts[:depth]) or "."
        view = _View(files, folder)
        if any(view.has(name) and re.search(pattern, view.text(name), re.M) for name, pattern in signs):
            return folder
    return None


def _variant(recipe: AppRecipe, files: Mapping[str, str | bytes], view: _View) -> AppRecipeVariant:
    above = _workspace(files, view.root)
    views = [view, *([_View(files, above)] if above is not None else [])]
    for variant in recipe.variants:
        if variant.when_files == ["@alone"]:
            if view.text("@alone"):
                return variant
            continue
        if not variant.when_files or any(place.match("|".join(variant.when_files)) for place in views):
            return variant
    return recipe.variants[-1]


def _version(recipe: AppRecipe, files: Mapping[str, str | bytes], view: _View, chosen: str | None) -> tuple[str, str]:
    """The version to build with, and the wish of the project when it cannot be met."""
    if not recipe.versions:
        return "", ""
    if chosen:
        if chosen not in recipe.versions:
            raise PlatformValidationError(f"{recipe.name} is offered as {', '.join(recipe.versions)}.")
        return chosen, ""
    above = _workspace(files, view.root)
    for place in [view, *([_View(files, above)] if above is not None else [])]:
        for glob, rule in recipe.version_files.items():
            for name in place.match(glob)[:4]:
                match = re.search(rule.removeprefix(">= "), place.text(name), re.M)
                if match is None:
                    continue
                wish = match[1].strip().strip("\"'")[:200]
                if not re.search(r"\d", wish):
                    if re.match(r"(?:lts|latest|node|stable|current|default|system|\*|x$)", wish, re.I):
                        continue
                    return recipe.default_version, wish
                expression = ">=" + wish if rule.startswith(">= ") else wish
                if version_fits(recipe.default_version, expression):
                    return recipe.default_version, ""
                fitting = sorted((key for key in recipe.versions if version_fits(key, expression)), key=_numbers)
                if fitting:
                    return fitting[0] if rule.startswith(">= ") else fitting[-1], ""
                return recipe.default_version, wish
    return recipe.default_version, ""


# ---- the result


@dataclass
class AppInspection:
    """What was found. ``plan`` is None when a needed answer is missing; ``draft`` then holds what is known."""

    plan: AppPlan | None = None
    language: str = ""
    language_name: str = ""
    root: str = "."
    confidence: float = 0.0
    explain: list[str] = field(default_factory=list)
    questions: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    alternatives: list[dict[str, Any]] = field(default_factory=list)
    projects: list[dict[str, Any]] = field(default_factory=list)
    hints: dict[str, Any] = field(default_factory=dict)
    draft: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        result = {name: getattr(self, name) for name in self.__dataclass_fields__ if name != "plan"}
        return {"plan": self.plan.model_dump(mode="json") if self.plan else None, **result}

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> AppInspection:
        return cls(**{**value, "plan": AppPlan.model_validate(value["plan"]) if value["plan"] else None})


def _question(identity: str, text: str, *, field_name: str = "", choices: list[dict[str, str]] | None = None, **more: Any) -> dict[str, Any]:
    return {"id": identity, "field": field_name or identity, "text": text, "choices": choices or [], **more}


def _shown(argv: Iterable[str]) -> str:
    words = [word if len(word) <= 200 and "\n" not in word else "(a short built-in script)" for word in argv]
    if len(words) == 3 and words[:2] == ["sh", "-c"]:
        return words[2].rpartition("exec ")[2]
    return " ".join(word if word.startswith("(a short") else shlex.quote(word) for word in words)


def _listed(values: Iterable[str]) -> str:
    items = list(values)
    return ", ".join(items[:-1]) + " and " + items[-1] if len(items) > 1 else "".join(items)


_KINDS = {"service": "a web service or web page that keeps running", "command": "a program that does one job and ends",
          "background": "a worker that keeps running in the background"}


def explain_plan(plan: AppPlan, *, recipes: Recipes | None = None) -> list[str]:
    """The plan in short sentences for a person who does not program."""
    recipe = (recipes if recipes is not None else load_recipes()).get(plan.language)
    name = recipe.name if recipe else {"container": "its own container file"}.get(plan.language, plan.language)
    text = [f"This is {_KINDS[plan.kind]}. It is built with {name}."]
    if plan.root != ".":
        text.append(f"Only the part in the folder {plan.root} becomes the app.")
    if plan.mode == "containerfile":
        text.append(f"The project brings its own building instructions ({plan.containerfile}). They are followed inside a closed container.")
    elif plan.fetch:
        text.append("First its packages are downloaded. Then it is built without any network, so its own code cannot send anything away.")
    elif plan.build:
        text.append("It is built without any network. Nothing has to be downloaded for it.")
    else:
        text.append("Nothing has to be downloaded or built for it.")
    if plan.system_packages:
        text.append(f"These system packages are added: {_listed(plan.system_packages)}.")
    if plan.build_hosts and (plan.fetch or plan.mode == "containerfile"):
        shown = _listed(plan.build_hosts) if len(plan.build_hosts) <= 8 else f"{len(plan.build_hosts)} known package servers, for example {_listed(plan.build_hosts[:3])}"
        text.append(f"During the download it can reach only {shown}. No password is given to it there.")
    if plan.argv:
        text.append(f"It is started with: {_shown(plan.argv)}")
    elif plan.mode == "containerfile":
        text.append("It is started in the way its container file says.")
    if plan.kind == "service":
        text.append(f"It answers on port {plan.port} inside its container. Lynewright opens it for you; nobody else can reach that port.")
    elif plan.kind == "command":
        text.append("It is started for each job and ends afterwards.")
    text.append(f"While it runs it can reach only {_listed(plan.hosts)}." if plan.hosts else "While it runs it cannot reach the internet.")
    text.append(f"What it saves in {plan.data_path} is kept. Everything else it writes is gone after a restart." if plan.data_path
                else "It keeps no files: what it writes is gone after a restart.")
    if plan.environment and (own := [key for key in plan.environment if not recipe or key not in recipe.environment]):
        text.append(f"It gets these settings: {_listed(own)}.")
    if plan.secrets:
        text.append(f"It gets these passwords or keys from your credentials: {_listed(item.name for item in plan.secrets)}.")
    text.append(f"It may use up to {plan.limits.memory_mb} MB of memory" + (f" and {plan.limits.data_mb} MB of storage." if plan.data_path else "."))
    return text


# ---- further hints


def _settings(view: _View) -> tuple[list[str], list[str]]:
    """Names of settings and of secrets that the project asks for. Values are never taken over."""
    names: dict[str, None] = {}
    for file in view.names:
        if "/" not in file and re.fullmatch(r"\.?env[._-](?:example|sample|template|dist|defaults?)|(?:example|sample)\.env|\.env\.\w+\.example", file, re.I):
            names |= dict.fromkeys(re.findall(r"^\s*(?:#\s*)?(?:export\s+)?([A-Z][A-Z0-9_]{1,79})\s*=", view.text(file), re.M))
    for _, text in view.code():
        names |= dict.fromkeys(first or second for first, second in _READS_SETTING.findall(text))
    wanted = [name for name in names if name not in _USUAL_SETTINGS and not contract._FORBIDDEN_ENV.match(name) and not _DATA_SETTING.fullmatch(name)][:40]
    secrets = [name for name in wanted if contract._SECRET_NAME.search(name) or _SECRET.search(name)]
    return [name for name in wanted if name not in secrets], secrets


def _addresses(view: _View) -> list[str]:
    hosts: dict[str, None] = {}
    for _, text in view.code():
        for line in text.splitlines():
            if not re.match(r"\s*(?://|#|\*|/\*)", line):
                hosts |= dict.fromkeys(host.lower() for host in _ADDRESS.findall(line))
    return [host for host in hosts if not _NOT_REACHED.search(host) and re.fullmatch(contract.HOST, host)][:MAX_CHOICES]


def _lock_hosts(view: _View, known: Iterable[str]) -> list[str]:
    hosts: dict[str, None] = {}
    for name in ("package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock", "uv.lock", "Cargo.lock", "Gemfile.lock",
                 "requirements.txt", ".npmrc", "pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts", "NuGet.config", "nuget.config"):
        patterns = {"pom.xml": r"<repository>(?:(?!<repository>).)*?</repository>", "package-lock.json": r'"resolved":\s*"[^"]+"', "npm-shrinkwrap.json": r'"resolved":\s*"[^"]+"',
                    "build.gradle": r"\burl\b.*", "build.gradle.kts": r"\burl\b.*", "settings.gradle": r"\burl\b.*", "settings.gradle.kts": r"\burl\b.*",
                    "Cargo.lock": r"\"git\+[^\"]+\"", "uv.lock": r"\b(?:registry|url|git)\s*=\s*\"[^\"]+\"", "bun.lock": r"\bhttps?://[^\s\"]{1,300}?\.tgz", "pnpm-lock.yaml": r"\btarball:.*"}
        text = view.long_text(name)
        for part in re.findall(patterns[name], text, re.S if name == "pom.xml" else 0)[:20_000] if name in patterns else [text]:
            hosts |= dict.fromkeys(host.lower() for host in _ADDRESS.findall(part))
    return [host for host in hosts if host not in known and re.fullmatch(contract.HOST, host) and not _NOT_REACHED.search(host)
            and host not in {"crates.io", "npmjs.com", "www.npmjs.com"}][:MAX_CHOICES]


def _functions(view: _View) -> list[dict[str, Any]]:
    """Public functions of a Python library, for a tool that calls them."""
    result: list[dict[str, Any]] = []
    for name in view.main_names:
        if not name.endswith(".py") or re.search(r"(?:^|/)(?:setup|conftest|test_\w*|\w*_test|__main__)\.py$", name) or name.count("/") > 3:
            continue
        module = _module(name)
        if any(part.startswith("_") for part in module.split(".")):
            continue
        try:
            tree = ast.parse(view.text(name))
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            continue
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.name.startswith("_") or node.name == "main":
                continue
            plain = [*node.args.posonlyargs, *node.args.args]
            needed = len(plain) - len(node.args.defaults)
            try:
                parameters = [{"name": item.arg, "type": ast.unparse(item.annotation) if item.annotation else "", "required": index < needed}
                              for index, item in enumerate(plain)]
                parameters += [{"name": item.arg, "type": ast.unparse(item.annotation) if item.annotation else "", "required": default is None}
                               for item, default in zip(node.args.kwonlyargs, node.args.kw_defaults)]
            except RecursionError:
                continue
            result.append({"module": module, "name": node.name, "parameters": parameters,
                           "about": (ast.get_docstring(node) or "").strip().partition("\n")[0][:300]})
            if len(result) >= MAX_FUNCTIONS:
                return result
    return result


def _describes_itself(view: _View, kind: str) -> tuple[str, str]:
    """How a running service explains itself: speaks and speaks_path."""
    if kind != "service":
        return "none", ""
    if view.depends & _MCP and view.shows(_MCP_WEB):
        return "mcp", "/mcp"
    for name, path in _DESCRIPTIONS.items():
        if name in view.depends and not (name == "fastapi" and view.shows(re.compile(r"openapi_url\s*=\s*None"))):
            return "openapi", path
    own = next((match[1] for _, text in view.code() if (match := _OWN_DESCRIPTION.search(text))), "")
    return ("openapi", own) if own else ("web", "")


def _port(start: _Start, recipe: AppRecipe, view: _View) -> tuple[int, str]:
    """The port of a service, and a warning when it cannot be used."""
    if start.ours or "{port}" in str(recipe.environment) or view.shows(_PORT_SETTING):
        return start.port, ""
    for _, text in view.code():
        for match in _FIXED_PORT.finditer(text):
            number = int(match[1])
            if 1024 <= number <= 65_535:
                return number, ""
            if number in {80, 443}:
                return start.port, (f"The program always uses port {number}, which only an administrator may open. "
                                    f"Change it so that it reads the port from the setting PORT.")
    return start.port, "The port of the program was not found. Check that it listens on the port in the setting PORT."


# ---- putting the plan together


def _plan_fields(candidate: _Candidate, start: _Start | None, files: Mapping[str, str | bytes], recipes: Recipes,
                 version: str, port: int, kind: str) -> dict[str, Any]:
    recipe, view = candidate.recipe, candidate.view
    variant = _variant(recipe, files, view)
    images = recipe.versions.get(version, {})
    values = {**{key: value for key, value in images.items() if not key.endswith("_image")}, "version": version}

    def steps(items: Iterable[AppStep]) -> list[AppStep]:
        return [AppStep(argv=[_fill(word, values) for word in step.argv], environment=dict(step.environment), optional=step.optional) for step in items]

    place = {"port": str(port), "version": version}
    environment = {key: _fill(value, place) for key, value in {**recipe.environment, **(start.environment if start else {})}.items()}
    known = recipes.system_packages.get(recipe.id, {})
    speaks, speaks_path = _describes_itself(view, kind)
    fields: dict[str, Any] = {
        "language": recipe.id, "recipe_sha256": recipe_sha256(recipe), "root": view.root,
        "build_image": images.get("build_image", recipe.build_image), "run_image": images.get("run_image", recipe.run_image),
        "system_packages": sorted({package for name in view.depends for package in known.get(name, [])}),
        "fetch": steps(variant.fetch), "build": steps(variant.build), "build_hosts": list(variant.build_hosts),
        "kind": kind, "argv": [_fill(word, place) for word in start.argv] if start else [], "port": port,
        "speaks": speaks, "speaks_path": speaks_path, "environment": environment, "limits": recipe.limits,
    }
    if kind == "service" and start is not None:
        found = next((match[1] for _, text in view.code() if (match := _HEALTH.search(text))), "")
        fields["health"] = contract.AppHealth(path=found)
    folder = next((match[1] for _, text in view.code() if (match := _DATA_SETTING.search(text))), "")
    if folder:
        fields["data_path"], environment[folder] = "/data", "/data"
    elif view.shows(_KEEPS_DATA) or view.depends & {"better-sqlite3", "sqlite3", "tinydb"}:
        fields["data_path"] = "/data"
    if kind == "command":
        fields["restart"] = contract.AppRestart(when="never")
    return fields


def _containerfiles(files: Mapping[str, str | bytes], root: str) -> list[str]:
    start = "" if root == "." else root + "/"
    names = [name for name in _View(files, root).names if re.fullmatch(r"(?:Containerfile|Dockerfile)(?:\.prod|\.production)?|(?:docker|deploy)/(?:Containerfile|Dockerfile)", name)]
    return [start + name for name in names]


def _build_folder(files: Mapping[str, str | bytes], root: str, name: str, text: str) -> tuple[str, str]:
    """The folder that the container file copies from, and its own name as seen from there.

    Usually that is the folder of the project part. Some files are written for the main folder; then they copy
    something that exists only there.
    """
    if root == "." or not name.startswith(root + "/"):
        return ".", name
    part, whole = _View(files, root), _View(files)

    def exists(view: _View, path: str) -> bool:
        return view.has(path) or view.has_folder(path)

    for words in re.findall(r"^\s*(?:COPY|ADD)\s+(?=\S)((?!.*--from=)[^\[\n].*)$", text, re.M | re.I):
        for path in [word.strip("/").removeprefix("./") for word in words.split()[:-1] if not word.startswith("--") and not re.search(r"[*?$:]", word)]:
            if path not in {"", "."} and not exists(part, path) and exists(whole, path):
                return ".", name
    return root, name[len(root) + 1:]


def _containerfile_plan(files: Mapping[str, str | bytes], root: str, name: str, *, kind: str | None, port: int | None) -> tuple[AppPlan | None, list[str]]:
    view = _View(files)
    text = _tidy(view.text(name).replace("\\\n", " "))
    stages = {match.lower() for match in re.findall(r"^\s*FROM\s+.*\sAS\s+(\S+)\s*$", text, re.M | re.I)}
    images = [image for image in re.findall(r"^\s*FROM\s+(?:--\S+\s+)*(\S+)", text, re.M | re.I) if image.lower() not in stages and image.lower() != "scratch"][:50]
    arguments = dict(re.findall(r"^\s*ARG\s+(\w+)=[\"']?([^\s\"']*)", text, re.M | re.I))
    images = [re.sub(r"\$\{?(\w+)(?::-[^}]{0,200})?\}?", lambda match: arguments.get(match[1], match[0]), image[:500])[:500] for image in images]
    warnings = [f"The container file starts from {image}, which is not from a registry that is allowed here."
                for image in images if not image_admitted(image)]
    if warnings:
        return None, warnings
    ports = [int(value) for value in re.findall(r"^\s*EXPOSE\s+(\d{1,5})\b", text, re.M | re.I)]
    usable = [value for value in ports if 1024 <= value <= 65_535]
    if ports and not usable:
        warnings.append(f"The container file uses port {ports[0]}, which only an administrator may open. It may not start here.")
    warnings.append("The program runs without administrator rights and cannot write to its own folder. Some container files do not expect that.")
    below = _View(files, root)
    wanted = kind or ("service" if ports or below.shows(_WEB) else "background" if below.shows(_WORKER) else "service")
    argv: list[str] = []
    if wanted == "command":
        match = re.findall(r"^\s*(?:ENTRYPOINT|CMD)\s+(\[.*\])\s*$", text, re.M | re.I)
        try:
            argv = [str(word) for word in json.loads(match[0])] if match else []
        except (ValueError, RecursionError):
            pass            # The shell would read this line; it is no list of words.
        if not argv:
            return None, [*warnings, "The container file does not say plainly which command it starts."]
    speaks, speaks_path = _describes_itself(below, wanted)
    place, short = _build_folder(files, root, name, text)
    return AppPlan(language="container", recipe_sha256=CONTAINERFILE_SHA256, mode="containerfile", root=place, containerfile=short,
                   build_hosts=list(CONTAINERFILE_HOSTS), kind=wanted, argv=argv, port=port or (usable or [8080])[0],
                   speaks=speaks, speaks_path=speaks_path,
                   restart=contract.AppRestart(when="never" if wanted == "command" else "always")), warnings


def _candidates(files: Mapping[str, str | bytes], recipes: Recipes) -> list[_Candidate]:
    """Every folder that looks like a project, the most likely one first."""
    folders: dict[str, None] = {".": None}
    globs = [(recipe, [glob for glob in recipe.detect_files]) for recipe in recipes.values()]
    manifests = {glob.rpartition("/")[2] for recipe, items in globs for glob in items if recipe.priority >= 50}
    patterns = [_pattern(name) for name in manifests]
    for name in sorted(files, key=lambda item: (item.count("/"), item)):
        folder, _, short = name.rpartition("/")
        if folder and folder.count("/") <= 3 and not _side(name) and any(pattern.fullmatch(short) for pattern in patterns):
            folders.setdefault(folder)
        if len(folders) > MAX_PROJECTS * 4:
            break
    found: list[_Candidate] = []
    for folder in folders:
        view = _View(files, folder)
        for recipe, items in globs:
            if view.match("|".join(items)) and (folder == "." or recipe.priority >= 50):
                found.append(_Candidate(recipe, folder, view, _starts(recipe, view)))
    # A folder that only holds common source files is no project of its own when its parent already is one.
    own = {item.root for item in found if item.view.match("|".join(name for name in _MANIFESTS))}
    found = [item for item in found if item.root == "." or item.root in own]
    top = {item.recipe.id for item in found if item.root == "." and item.starts}

    def order(item: _Candidate) -> tuple[Any, ...]:
        inside = item.root != "." and item.recipe.id in top
        return (-item.score + (0.5 if inside else 0), item.root.count("/") + (item.root != "."), -item.recipe.priority, item.root)

    return sorted(found, key=order)[:MAX_PROJECTS]


_MANIFESTS = ("requirements.txt", "pyproject.toml", "setup.py", "setup.cfg", "Pipfile", "package.json", "go.mod", "Cargo.toml", "pom.xml", "build.gradle",
              "build.gradle.kts", "Gemfile", "composer.json", "*.csproj", "*.fsproj", "*.vbproj", "deno.json", "deno.jsonc")


def _number(value: int | str | None, text: str) -> int | None:
    """A number that a person chose. A form sends it as text."""
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not re.fullmatch(r"\d{1,5}", str(value)):
        raise PlatformValidationError(text)
    return int(value)


def inspect_source(files: Mapping[str, str | bytes], *, recipes: Recipes | None = None, **answers: Any) -> AppInspection:
    """``look_at_source`` in the second process of ``app_reading``, because the files come from strangers."""
    if recipes is not None:
        return look_at_source(files, recipes=recipes, **answers)
    from app.services import app_reading

    return AppInspection.from_dict(app_reading.read("source", files=dict(files), answers=_known_answers(answers)))


def _known_answers(answers: dict[str, Any]) -> dict[str, Any]:
    if unknown := set(answers) - {"root", "language", "start", "kind", "port", "version"}:
        raise TypeError(f"There is no answer called {sorted(unknown)[0]}.")
    return answers


def look_at_source(files: Mapping[str, str | bytes], *, root: str | None = None, language: str | None = None, start: int | str | None = None,
                   kind: str | None = None, port: int | str | None = None, version: str | None = None, recipes: Recipes | None = None) -> AppInspection:
    """Looks at the files and proposes a plan. The other arguments are the answers of a person to ``questions``.

    ``language`` may be ``container`` to use the project's own container file. ``start`` is the number of one of the
    ``hints["starts"]``.
    """
    known = recipes if recipes is not None else load_recipes()
    if not files:
        raise PlatformValidationError("There are no files to look at.")
    root, language, kind, version = root or None, language or None, kind or None, version or None
    start = _number(start, "This way to start the program does not exist.")
    port = _number(port, "A port is a number between 1024 and 65535.")
    if port is not None and not 1024 <= port <= 65_535:
        raise PlatformValidationError("A port is a number between 1024 and 65535.")
    if kind not in {None, *_KINDS}:
        raise PlatformValidationError("An app is a service, a command or a background program.")
    if root not in {None, "."}:
        try:
            validate_relative_path(str(root))
        except ValueError as exc:
            raise PlatformValidationError("The folder of the project is not valid.") from exc
        if not any(name.startswith(f"{root}/") for name in files):
            raise PlatformValidationError(f"There is no folder {root} in this project.")
    if language not in {None, "container"} and language not in known:
        raise PlatformValidationError(f"The language {language} is not known. Known are {', '.join(known)}.")
    everything = _candidates(files, known)
    fitting = [item for item in everything if root in {None, item.root} and language in {None, item.recipe.id}]
    if not fitting and language not in {None, "container"}:
        view = _View(files, root or ".")
        fitting = [_Candidate(known[language], view.root, view, _starts(known[language], view))]
    result = AppInspection()
    result.warnings += known.problems
    result.projects = _projects(everything)
    chosen = fitting[0] if fitting and language != "container" else None
    place = chosen.root if chosen else root or "."
    containers = _containerfiles(files, place) or (_containerfiles(files, ".") if place != "." else [])
    if chosen is None:
        return _from_containerfile(result, files, place, containers, known, asked=language == "container", kind=kind, port=port)
    _describe(result, chosen, files, known, start=start, kind=kind, port=port, version=version)
    if root is None and language is None:
        _offer_others(result, chosen, everything)
    for name in containers[:2]:
        offered, notes = _containerfile_plan(files, place, name, kind=result.plan.kind if result.plan else kind, port=port)
        if offered is not None:
            result.alternatives.append({"kind": "containerfile", "label": f"Follow the building instructions of the project ({name})", "language": "container",
                                        "root": offered.root, "plan": offered.model_dump(mode="json"), "warnings": notes})
    if any(re.fullmatch(r"(?:docker-)?compose(?:\.\w+)?\.ya?ml", name) for name in files):
        result.warnings.append("The project also describes several parts that run together, for example with a database. Only one part is set up here.")
    return result


def _projects(candidates: list[_Candidate]) -> list[dict[str, Any]]:
    folders: dict[str, dict[str, Any]] = {}
    for item in candidates:
        folders.setdefault(item.root, {"root": item.root, "language": item.recipe.id, "language_name": item.recipe.name,
                                       "kind": item.starts[0].kind if item.starts else "library"})
    return list(folders.values())


def _offer_others(result: AppInspection, chosen: _Candidate, everything: list[_Candidate]) -> None:
    for item in everything:
        if item is chosen or (item.root == chosen.root and item.recipe.priority < 50 <= chosen.recipe.priority):
            continue
        where = "the main folder" if item.root == "." else f"the folder {item.root}"
        result.alternatives.append({"kind": "project" if item.root != chosen.root else "language", "language": item.recipe.id, "root": item.root,
                                    "label": f"{item.recipe.name} in {where}"})
    folders = [item for item in result.projects if item["kind"] != "library"]
    if len(folders) > 1 and chosen.root != ".":
        result.confidence = min(result.confidence, 0.5)
        result.questions.insert(0, _question("root", "This project has several parts. Which one should run?", choices=[
            {"value": item["root"], "label": f"{item['root'] if item['root'] != '.' else 'Main folder'} ({item['language_name']})"} for item in folders]))


def _describe(result: AppInspection, chosen: _Candidate, files: Mapping[str, str | bytes], recipes: Recipes, *,
              start: int | None, kind: str | None, port: int | None, version: str | None) -> None:
    recipe, view = chosen.recipe, chosen.view
    if start is not None and not 0 <= start < len(chosen.starts):
        raise PlatformValidationError("This way to start the program does not exist.")
    begin = chosen.starts[start or 0] if chosen.starts else None
    use = kind or (begin.kind if begin else "command")
    wanted_version, missing = _version(recipe, files, view, version)
    found_port, port_warning = _port(begin, recipe, view) if begin and use == "service" else (begin.port if begin else 8080, "")
    fields = _plan_fields(chosen, begin, files, recipes, wanted_version, port or found_port, use)
    result.language, result.language_name, result.root = recipe.id, recipe.name, chosen.root
    result.confidence = 1.0 if start is not None and kind else chosen.score
    result.draft = json.loads(json.dumps(fields, default=lambda item: item.model_dump(mode="json")))
    if port_warning and port is None:
        result.warnings.append(port_warning)
    if missing:
        result.warnings.append(f"The project asks for {recipe.name} {missing}, which is not offered here. {wanted_version} is used instead.")
        result.questions.append(_question("version", f"Which version should be used? The project asks for {missing}.",
                                          choices=[{"value": key, "label": key} for key in recipe.versions]))
    result.hints = _hints(chosen, begin, use, fields)
    if begin is None:
        functions = result.hints.get("library", {}).get("functions", [])
        if functions:
            result.questions.append(_question("functions", "This is a library, so it does not start by itself. Which of its functions should become tools?",
                                              choices=[{"value": f"{item['module']}:{item['name']}", "label": f"{item['name']}: {item['about']}".rstrip(": ")} for item in functions]))
            result.explain = [f"This is a library in {recipe.name}. It has {len(functions)} functions that other programs can use, but nothing that starts by itself."]
        else:
            result.questions.append(_question("argv", "How is the program started? For example: python main.py", field_name="argv"))
            result.explain = [f"This is a project in {recipe.name}. It was not clear how it is started."]
    else:
        try:
            result.plan = AppPlan(**fields)
        except ValidationError as exc:
            result.warnings.append(f"No plan could be made: {exc.errors()[0]['msg']}")
        if result.plan is not None:
            result.explain = explain_plan(result.plan, recipes=recipes)
        if len(chosen.starts) > 1 and start is None and chosen.starts[0].rank == chosen.starts[1].rank:
            result.questions.append(_question("start", "The project can be started in several ways. Which one is right?", field_name="argv",
                                              choices=[{"value": str(index), "label": _shown(_fill(word, {"port": str(item.port)}) for word in item.argv)} for index, item in enumerate(chosen.starts)]))
        if not begin.certain and kind is None:
            result.questions.append(_question("kind", "What kind of program is it?", choices=[{"value": key, "label": value} for key, value in _KINDS.items()], suggested=use))
    _ask_about_settings(result, view, fields)


def _hints(chosen: _Candidate, begin: _Start | None, kind: str, fields: dict[str, Any]) -> dict[str, Any]:
    view = chosen.view
    programs = [{"name": line.partition(" ")[0], "target": line.partition(" ")[2]} for line in view.facts()["programs"]][:MAX_CHOICES * 2]
    port = fields["port"]
    hints: dict[str, Any] = {
        "looks_like": kind if begin else "library",
        "frameworks": sorted(label for name, label in _FRAMEWORKS.items() if name in view.depends),
        "programs": programs,
        "starts": [{"number": index, "argv": [_fill(word, {"port": str(item.port)}) for word in item.argv], "kind": item.kind,
                    "found_in": item.file if not item.file.startswith("@") else item.target.partition("=")[0].partition(" ")[0]} for index, item in enumerate(chosen.starts)],
        "worker": view.shows(_WORKER),
        "package_tool": _variant(chosen.recipe, view.files, view).id,
    }
    if kind == "service":
        hints["web"] = {"port": port, "speaks": fields["speaks"], "path": fields["speaks_path"]}
    descriptions = [name for name in view.main_names if re.fullmatch(r"(?:.+/)?(?:openapi|swagger)\.(?:json|ya?ml)", name)]
    if descriptions:
        hints["openapi_files"] = descriptions[:4]
    if view.depends & _MCP:
        hints["mcp"] = "web" if view.shows(_MCP_WEB) else "standard_input"
    if chosen.recipe.id == "python" and (functions := _functions(view)):
        hints["library"] = {"functions": functions}
    return hints


def _ask_about_settings(result: AppInspection, view: _View, fields: dict[str, Any]) -> None:
    settings, secrets = _settings(view)
    given = set(fields["environment"])
    for name in secrets:
        result.questions.append(_question(f"secret:{name}", f"The program asks for {name}. Which stored password or key should it get?", field_name="secrets", name=name, optional=True))
    for name in settings:
        if name not in given:
            result.questions.append(_question(f"setting:{name}", f"The program has a setting {name}. Leave it empty to use its own value.", field_name="environment", name=name, optional=True))
    if hosts := _addresses(view):
        result.questions.append(_question("hosts", "The program names these addresses. Which of them may it reach while it runs?", choices=[{"value": host, "label": host} for host in hosts],
                                          several=True, optional=True))
    if fields["build_hosts"] and (others := _lock_hosts(view, fields["build_hosts"])):
        result.questions.append(_question("build_hosts", "Some packages come from other servers. May they be reached during the download?",
                                          choices=[{"value": host, "label": host} for host in others], several=True, optional=True))
        result.warnings.append(f"The download fails unless these servers are allowed too: {_listed(others)}.")
    if result.hints.get("package_tool") == "pnpm" and view.root != "." and not view.has("pnpm-lock.yaml"):
        result.warnings.append("This part shares its packages with other parts through pnpm. That is not supported for a single part; use its container file.")
    folders = re.findall(r"^\s*(?:-e\s+|--editable[ =])?(\.\.?/[^\s#]+)", view.text("requirements.txt"), re.M)
    if folders and fields.get("language") == "python":
        result.warnings.append(f"requirements.txt names folders of the project ({_listed(folders[:4])}). They are not installed as packages.")
    if fields.get("language") == "python" and view.text("@alone") and (missing := _unlisted_imports(view)):
        result.warnings.append(f"The program uses {_listed(missing)}, but no file names its packages. Add a requirements.txt with them, or it will not start.")
    if view.depends & _DATABASES:
        result.warnings.append("The program seems to use a database server. That is not part of this app, so its address has to be given as a setting.")
    if fields.get("data_path") and "/data" not in fields["environment"].values():
        result.warnings.append("The program seems to save files. Only the folder /data is kept, so set the place of its files to that folder.")
    if fields["kind"] == "service" and view.shows(_OWN_ADDRESS_ONLY):
        result.warnings.append("The program may listen only for its own computer (127.0.0.1). It has to listen on 0.0.0.0 to be reached.")
    if result.hints.get("mcp") == "standard_input" and fields["kind"] != "service":
        result.warnings.append("This is an MCP server that talks over standard input. It needs its web form (streamable HTTP) to be used as an app.")
    if view.shows(re.compile(r"next/font/google")):
        result.warnings.append("The pages load fonts from Google while they are built. The build has no network, so keep the fonts in the project instead.")


def _from_containerfile(result: AppInspection, files: Mapping[str, str | bytes], place: str, containers: list[str], recipes: Recipes, *,
                        asked: bool, kind: str | None, port: int | None) -> AppInspection:
    result.root = place
    for name in containers:
        plan, warnings = _containerfile_plan(files, place, name, kind=kind, port=port)
        result.warnings += warnings
        if plan is None:
            continue
        result.plan, result.language, result.language_name, result.confidence = plan, "container", "Container file", 0.9 if asked else 0.6
        result.draft, result.explain = plan.model_dump(mode="json"), explain_plan(plan, recipes=recipes)
        view = _View(files, place)
        result.hints = {"looks_like": plan.kind, "frameworks": [], "programs": [], "starts": [], "worker": view.shows(_WORKER)}
        _ask_about_settings(result, view, {"environment": {}, "build_hosts": plan.build_hosts, "kind": plan.kind, "language": plan.language})
        return result
    result.explain = ["No project in a known language was found." if not asked else "The project has no container file that can be used here."]
    result.questions.append(_question("language", "Which language is the project written in?",
                                      choices=[{"value": item.id, "label": item.name} for item in recipes.values()]))
    return result


# ---- archives


def _limits() -> tuple[int, int, int, int]:
    from app.services.integration_drafts import (
        MAX_SOURCE_ARCHIVE_BYTES, MAX_SOURCE_ARCHIVE_EXPANDED_BYTES, MAX_SOURCE_ARCHIVE_FILES, MAX_SOURCE_ARCHIVE_TAR_BYTES,
    )
    return MAX_SOURCE_ARCHIVE_BYTES, MAX_SOURCE_ARCHIVE_EXPANDED_BYTES, MAX_SOURCE_ARCHIVE_FILES, MAX_SOURCE_ARCHIVE_TAR_BYTES


class _Counted(io.RawIOBase):
    """Stops when a small file expands to too much, also before the first entry is known."""

    def __init__(self, stream: Any, most: int) -> None:
        self._stream, self._left = stream, most

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        data = self._stream.read(len(buffer))
        self._left -= len(data)
        if self._left < 0:
            raise PlatformValidationError("The source is too large when it is unpacked.")
        buffer[:len(data)] = data
        return len(data)


def _read_archive(path: str | Path | bytes, *, largest_file: int | None, most_kept: int) -> dict[str, bytes]:
    """All names, and the content of files up to ``largest_file``. One common top folder is taken off."""
    most_bytes, expanded, most_files, tar_bytes = _limits()
    if not isinstance(path, bytes) and Path(path).stat().st_size > most_bytes or isinstance(path, bytes) and len(path) > most_bytes:
        raise PlatformValidationError(f"The source is too large: at most {most_bytes // 1_000_000} MB are possible.")
    found: dict[str, bytes] = {}
    seen: set[str] = set()
    total = kept = 0
    top = ""
    try:
        with (io.BytesIO(path) if isinstance(path, bytes) else Path(path).open("rb")) as raw, gzip.GzipFile(fileobj=raw, mode="rb") as opened, \
                tarfile.open(fileobj=io.BufferedReader(_Counted(opened, tar_bytes)), mode="r|") as archive:
            for number, member in enumerate(archive):
                name = member.name.removesuffix("/") if member.isdir() else member.name
                name = name.removeprefix("./") if name != "." else ""
                if not name and member.isdir():
                    continue
                try:
                    validate_relative_path(name)
                except ValueError as exc:
                    raise PlatformValidationError("The source contains a file name that is not allowed.") from exc
                if name in seen:
                    raise PlatformValidationError("The source names the same file twice.")
                seen.add(name)
                if member.isdir():
                    top = name if number == 0 and "/" not in name else top
                    continue
                if not member.isfile():
                    raise PlatformValidationError("The source contains links or special files. They are not supported.")
                total += member.size
                if len(found) >= most_files or total > expanded:
                    raise PlatformValidationError(f"The source is too large: at most {most_files} files and {expanded // 1_000_000} MB are possible.")
                body = b""
                if largest_file is None or (member.size <= largest_file and kept + member.size <= most_kept):
                    kept += member.size
                    if kept > most_kept:
                        raise PlatformValidationError(f"The files are larger than {most_kept // 1_000_000} MB together.")
                    stream = archive.extractfile(member)
                    body = stream.read() if stream is not None else b""
                    if len(body) != member.size:
                        raise PlatformValidationError("The source ends too early.")
                found[name] = body
    except (tarfile.TarError, OSError, EOFError, gzip.BadGzipFile) as exc:
        raise PlatformValidationError("The source is not a readable .tar.gz file.") from exc
    if not found:
        raise PlatformValidationError("The source has no files.")
    if top and all(name.startswith(top + "/") for name in found):
        found = {name[len(top) + 1:]: body for name, body in found.items()}
    return found


def files_from_archive(path: str | Path | bytes, *, most_bytes: int = MAX_KEPT_BYTES) -> dict[str, bytes]:
    """Every file with its content, or an error when they are larger than ``most_bytes`` together."""
    return _read_archive(path, largest_file=None, most_kept=most_bytes)


def archive_from_files(files: Mapping[str, str | bytes]) -> bytes:
    """A .tar.gz with the files at its top. Equal files always give equal bytes."""
    if not files:
        raise PlatformValidationError("There are no files.")
    target = io.BytesIO()
    with gzip.GzipFile(filename="", fileobj=target, mode="wb", mtime=0, compresslevel=6) as packed, \
            tarfile.open(fileobj=packed, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for name in sorted(files):
            try:
                validate_relative_path(name)
            except ValueError as exc:
                raise PlatformValidationError(f"The file name {name[:120]!r} is not allowed.") from exc
            body = files[name]
            body = body.encode("utf-8") if isinstance(body, str) else body
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode, entry.mtime = len(body), 0o755 if body[:2] == b"#!" else 0o644, 0
            archive.addfile(entry, io.BytesIO(body))
    return target.getvalue()


def inspect_archive(path: str | Path | bytes, **answers: Any) -> AppInspection:
    """Like ``inspect_source`` for a .tar.gz file. It is read within limits and never unpacked to disk."""
    if "recipes" in answers:
        return look_at_archive(path, **answers)
    from app.services import app_reading

    return AppInspection.from_dict(app_reading.read(
        "archive", path=path if isinstance(path, bytes) else str(Path(path).resolve()), limits=_limits(), answers=_known_answers(answers)))


def look_at_archive(path: str | Path | bytes, **answers: Any) -> AppInspection:
    return look_at_source(_read_archive(path, largest_file=MAX_TEXT_BYTES * 4, most_kept=MAX_KEPT_BYTES), **answers)
