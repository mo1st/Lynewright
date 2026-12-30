# SPDX-License-Identifier: AGPL-3.0-or-later
"""Drafts an OpenAPI document for a web service that does not publish one.

Routes are found by reading the source; nothing runs. The draft shows addresses, methods and the values
that are plainly named in the code. It does not know answers, sign-in or rules, so a person checks it.
"""
from __future__ import annotations

import ast
from bisect import bisect_right
from itertools import islice
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

MAX_FILE_BYTES = 1_000_000
MAX_PATH_CHARS = 500
MAX_ROUTES = 300
_METHODS = ("get", "post", "put", "patch", "delete", "head")
_SKIPPED = {"node_modules", "vendor", "test", "tests", "__tests__", "spec", "specs", "dist", "build", ".venv", "venv", "site-packages", "docs", "examples", "public", "static"}
_HTTP = "|".join(_METHODS)
# Outside of texts and indentation a gap means nothing, and the patterns below look over it from many places.
_LONG_GAP = re.compile(r"(?<!\s)\s{200,}")


@dataclass
class _Route:
    method: str
    path: str
    file: str
    name: str = ""
    about: str = ""
    types: dict[str, str] = field(default_factory=dict)
    query: list[str] = field(default_factory=list)
    body: list[str] = field(default_factory=list)
    uploads: list[str] = field(default_factory=list)
    has_body: bool = False


def openapi_for_web(files: dict[str, bytes], *, name: str = "Web service") -> dict[str, Any] | None:
    """A draft for Flask, FastAPI, Django, Express, Go, Sinatra and Laravel; ``None`` when no route was found."""
    texts = {
        path: _LONG_GAP.sub("\n", files[path].decode("utf-8", errors="replace")) for path in sorted(files)
        if len(files[path]) <= MAX_FILE_BYTES and not {part.lower() for part in PurePosixPath(path).parts[:-1]} & _SKIPPED
        and not re.search(r"(?:^|/)test_|[._](?:test|spec)\.|\.min\.js$|_test\.go$", path)
    }
    routes: list[_Route] = []
    routes += _python_routes({path: text for path, text in texts.items() if path.endswith(".py")})
    routes += _node_routes({path: _without_comments(text, "js") for path, text in texts.items() if re.search(r"\.(?:js|mjs|cjs|ts)$", path) and not path.endswith(".d.ts")})
    for path, text in texts.items():
        if path.endswith(".go"):
            routes += _go_routes(path, _without_comments(text, "js"))
        elif path.endswith(".rb"):
            routes += _sinatra_routes(path, _without_comments(text, "rb"))
        elif path.endswith(".php") and "Route::" in text:
            routes += _laravel_routes(path, _without_comments(text, "js"))
    return _document(name, routes[:MAX_ROUTES]) if routes else None


def _without_comments(text: str, style: str) -> str:
    """Blanks comments, but leaves texts such as "http://..." alone."""
    strings = r"\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`"
    comments = r"#[^\n]*" if style == "rb" else r"/\*.*?\*/|//[^\n]*"
    # The end is added so that a comment without one is still only looked at once.
    return re.sub(f"({strings})|{comments}", lambda match: match.group(1) or " ", text + ("*/" if style != "rb" else ""), flags=re.DOTALL)


def _join(*parts: str) -> str:
    path = "/" + "/".join(part.strip("/") for part in parts if part.strip("/"))
    return path + "/" if parts and parts[-1].endswith("/") and path != "/" else path


# ---------------------------------------------------------------- Python

def _text(node: ast.AST | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _keyword(call: ast.Call, name: str) -> ast.expr | None:
    return next((item.value for item in call.keywords if item.arg == name), None)


def _python_routes(texts: dict[str, str]) -> list[_Route]:
    trees: dict[str, ast.Module] = {}
    for path, text in texts.items():
        if re.search(r"\b(?:flask|fastapi|quart|starlette|django|sanic|bottle)\b", text):
            try:
                trees[path] = ast.parse(text)
            except (SyntaxError, ValueError, RecursionError, MemoryError):      # MemoryError: nested too deeply for the parser
                continue
    prefixes = _python_prefixes(trees)
    routes: list[_Route] = []
    for path, tree in trees.items():
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for item in node.decorator_list:
                    if len(routes) < MAX_ROUTES:
                        routes += _decorated(item, node, path, prefixes)
    return routes + _django_routes(trees)


def _python_prefixes(trees: dict[str, ast.Module]) -> dict[str, str]:
    """Prefixes of blueprints and routers by the name of their variable."""
    own: dict[str, str] = {}
    replaced: dict[str, str] = {}
    outer: dict[str, str] = {}
    for tree in trees.values():
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and isinstance(node.targets[0], ast.Name):
                kind = getattr(node.value.func, "id", getattr(node.value.func, "attr", ""))
                if kind in {"Blueprint", "APIRouter"}:
                    own[node.targets[0].id] = _text(_keyword(node.value, "url_prefix") or _keyword(node.value, "prefix")) or ""
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in {"register_blueprint", "include_router"} and node.args:
                target = node.args[0]
                name = target.id if isinstance(target, ast.Name) else target.value.id if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) else ""
                if node.func.attr == "register_blueprint":
                    prefix = _text(_keyword(node, "url_prefix"))
                    if prefix is not None:
                        replaced[name] = prefix     # Flask: this one replaces the own prefix
                else:
                    outer[name] = _text(_keyword(node, "prefix")) or ""
    own |= replaced
    return {name: outer.get(name, "") + own.get(name, "") for name in {*own, *outer}}


def _decorated(item: ast.expr, node: ast.FunctionDef | ast.AsyncFunctionDef, file: str, prefixes: dict[str, str]) -> list[_Route]:
    if not isinstance(item, ast.Call) or not isinstance(item.func, ast.Attribute) or not isinstance(item.func.value, ast.Name) or not item.args:
        return []
    path = _text(item.args[0])
    if path is None or not (path.startswith("/") or path == "") or len(path) > MAX_PATH_CHARS:
        return []
    kind = item.func.attr
    if kind in {"route", "api_route"}:
        given = _keyword(item, "methods")
        methods = [text.lower() for entry in getattr(given, "elts", []) if (text := _text(entry))] or ["get"]
    elif kind in _METHODS:
        methods = [kind]
    else:
        return []
    types: dict[str, str] = {}

    def flask(match: re.Match[str]) -> str:
        types[match.group(2)] = {"int": "integer", "float": "number"}.get(match.group(1) or "", "string")
        return "{" + match.group(2) + "}"

    clean = re.sub(r"<(?:(\w+)(?:\([^)]*\))?:)?(\w+)>", flask, path)
    clean = re.sub(r"\{(\w+):\w+\}", r"{\1}", clean)
    about = (ast.get_docstring(node) or "").split("\n\n")[0]
    query, body, uploads, has_body = _request_values(node)
    placed = set(re.findall(r"\{(\w+)\}", clean))
    for argument in [*node.args.args, *node.args.kwonlyargs]:       # FastAPI declares values in the function
        hint = {"int": "integer", "float": "number", "bool": "boolean", "str": "string"}.get(getattr(argument.annotation, "id", ""))
        if hint and argument.arg in placed:
            types[argument.arg] = hint
        elif hint and kind != "route":
            query.append(argument.arg)
            types[argument.arg] = hint
        elif isinstance(argument.annotation, ast.Name) and argument.annotation.id == "UploadFile":
            uploads.append(argument.arg)
        elif isinstance(argument.annotation, ast.Name) and argument.annotation.id not in {"Request", "Response", "BackgroundTasks", "WebSocket", "Session"} and kind in {"post", "put", "patch"}:
            has_body = True
    place = prefixes.get(item.func.value.id, "")
    return [
        _Route(method, _join(place, clean) if place else clean or "/", file, node.name, about, dict(types), list(query), list(body), list(uploads), has_body)
        for method in methods if method in _METHODS
    ]


def _request_values(node: ast.AST) -> tuple[list[str], list[str], list[str], bool]:
    """Names in ``request.args.get("q")``, ``request.form["x"]``, ``request.files["f"]`` and ``request.get_json()``."""
    query: list[str] = []
    body: list[str] = []
    uploads: list[str] = []
    has_body = False
    for part in ast.walk(node):
        if isinstance(part, ast.Attribute) and isinstance(part.value, ast.Name) and part.value.id == "request" and part.attr in {"json", "get_json", "data"}:
            has_body = True
        holder, name = None, None
        if isinstance(part, ast.Call) and isinstance(part.func, ast.Attribute) and part.func.attr in {"get", "getlist"} and part.args:
            holder, name = part.func.value, _text(part.args[0])
        elif isinstance(part, ast.Subscript):
            holder, name = part.value, _text(part.slice)
        if name and isinstance(holder, ast.Attribute) and isinstance(holder.value, ast.Name) and holder.value.id == "request":
            target = {"args": query, "GET": query, "query_params": query, "form": body, "POST": body, "files": uploads, "FILES": uploads}.get(holder.attr)
            if target is not None and name not in target:
                target.append(name)
    return query, body, uploads, has_body


def _django_routes(trees: dict[str, ast.Module]) -> list[_Route]:
    lists: dict[str, list[tuple[str, ast.Call]]] = {}
    for path, tree in trees.items():
        for node in ast.walk(tree):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AugAssign) else []
            if any(isinstance(item, ast.Name) and item.id == "urlpatterns" for item in targets):
                for call in ast.walk(node.value):
                    if isinstance(call, ast.Call) and getattr(call.func, "id", "") == "path" and len(call.args) > 1 and (text := _text(call.args[0])) is not None \
                            and len(text) <= MAX_PATH_CHARS and sum(map(len, lists.values())) < MAX_ROUTES:
                        lists.setdefault(path, []).append((text, call))
    included: dict[str, str] = {}
    modules = {path.removesuffix(".py").replace("/", "."): path for path in lists}
    links: list[tuple[str, str, str]] = []
    for path, entries in lists.items():
        for text, call in entries:
            target = call.args[1]
            if isinstance(target, ast.Call) and getattr(target.func, "id", "") == "include" and target.args and (module := _text(target.args[0])):
                found = next((file for name, file in modules.items() if name == module or name.endswith("." + module)), None)
                if found:
                    links.append((path, text, found))
    for _ in range(3):      # an included file can include another one
        for source, text, target in links:
            included[target] = (included.get(source, "") + text)[:MAX_PATH_CHARS]
    routes: list[_Route] = []
    views: dict[str, ast.AST] = {}
    for tree in trees.values():
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                views.setdefault(node.name, node)
    seen: dict[str, tuple[list[str], list[str], list[str], bool]] = {}
    for path, entries in lists.items():
        for text, call in entries:
            target = call.args[1]
            if isinstance(target, ast.Call) and getattr(target.func, "id", "") == "include" or ast.unparse(target).startswith("admin."):
                continue
            types: dict[str, str] = {}

            def convert(match: re.Match[str]) -> str:
                types[match.group(2)] = "integer" if match.group(1) == "int" else "string"
                return "{" + match.group(2) + "}"

            clean = re.sub(r"<(?:(\w+):)?(\w+)>", convert, included.get(path, "") + text)
            view = ast.unparse(target).split("(")[0].removesuffix(".as_view").split(".")[-1]
            if view not in seen:
                seen[view] = _request_values(views[view]) if view in views else ([], [], [], False)
            query, body, uploads, _ = seen[view]
            method = "post" if body or uploads else "get"
            routes.append(_Route(method, "/" + clean, path, view, "The method is a guess; Django decides it in the view.", types, query, body, uploads))
    return routes


# ---------------------------------------------------------------- other languages

def _colon(path: str) -> str:
    """``/users/:id`` and ``/files/*name`` as ``/users/{id}``."""
    return re.sub(r"[:*](\w+)(?:\([^)]*\))?\??", r"{\1}", path)


def _node_routes(texts: dict[str, str]) -> list[_Route]:
    routes: list[_Route] = []
    texts = {path: text for path, text in texts.items() if re.search(r"['\"`](?:express|fastify|hono|@hono/[\w-]+|koa-router|@koa/router|polka|restify)['\"`/]|\bRouter\(", text)}
    mounted = _node_mounts(texts)
    quoted = r"\(\s*(?P<quote>['\"`])(?P<path>/[^'\"`\n]{0,500})(?P=quote)"
    for file, text in texts.items():
        found: list[tuple[int, str, str, str]] = []
        for match in re.finditer(r"\b(\w+)\s*\.\s*(" + _HTTP + r"|all)\s*" + quoted + r"\s*,", text):
            if match.group(1) not in {"axios", "http", "https", "client", "api", "request", "fetch", "supertest", "agent"}:
                found.append((match.start(), match.group(1), match.group(2), match["path"]))
        for match in islice(re.finditer(r"\b(\w+)\s*\.\s*route\s*" + quoted + r"\s*\)", text), MAX_ROUTES):
            chain = text[match.end():match.end() + 4000]
            chain = re.split(r"\n\s*(?:\w+\.|const |module\.|export )", chain)[0]
            for method in re.findall(r"\)?\s*\.\s*(" + _HTTP + r")\s*\(", chain):
                found.append((match.start(), match.group(1), method, match["path"]))
        found = sorted(found)[:MAX_ROUTES]
        starts = [item[0] for item in found]
        for start, owner, method, path in found:
            following = starts[bisect_right(starts, start)] if starts[-1] > start else start + 3000
            block = text[start:min(following, start + 3000)]
            query = re.findall(r"\breq(?:uest)?\.query\.(\w+)", block)
            query += [name for group in re.findall(r"\{([\w\s,]+)\}\s*=\s*req(?:uest)?\.query\b", block) for name in re.findall(r"\w+", group)]
            body = re.findall(r"\breq(?:uest)?\.body\.(\w+)", block)
            body += [name for group in re.findall(r"\{([\w\s,]+)\}\s*=\s*req(?:uest)?\.body\b", block) for name in re.findall(r"\w+", group)]
            uploads = re.findall(r"\.single\(\s*['\"](\w+)['\"]", block)
            prefix = mounted.get((file, owner), mounted.get((file, ""), ""))
            for one in ("get", "post") if method == "all" else (method,):
                routes.append(_Route(one, _colon(_join(prefix, path.rstrip("/"))), file, query=query, body=body, uploads=uploads, has_body=bool(re.search(r"\breq(?:uest)?\.body\b", block))))
    return routes


def _node_mounts(texts: dict[str, str]) -> dict[tuple[str, str], str]:
    """Where ``app.use("/api", router)`` puts the routes of a variable or of another file."""
    mounted: dict[tuple[str, str], str] = {}
    places: dict[str, list[str]] = {}
    for other in texts:
        places.setdefault(re.sub(r"(?:/index)?\.\w+$", "", other), []).append(other)
    for file, text in texts.items():
        imports = {name: target for name, target in re.findall(r"\b(?:const|let|var)\s+(\w+)\s*=\s*require\(\s*['\"](\.[^'\"]+)['\"]", text)}
        imports |= {name: target for name, target in re.findall(r"\bimport\s+(\w+)\s+from\s+['\"](\.[^'\"]+)['\"]", text)}
        for prefix, rest in re.findall(r"\.use\(\s*['\"`](/[^'\"`]*)['\"`]\s*,\s*([^;\n]+)", text):
            direct = re.search(r"require\(\s*['\"](\.[^'\"]+)['\"]", rest)
            name = (re.findall(r"\b(\w+)\b(?=\s*\)|\s*$)", rest) or [""])[-1]
            target = direct.group(1) if direct else imports.get(name)
            if target is None:
                mounted[(file, name)] = prefix
                continue
            parts: list[str] = list(PurePosixPath(file).parent.parts)
            for part in PurePosixPath(target).parts:
                parts = parts[:-1] if part == ".." else parts if part == "." else [*parts, part]
            base = "/".join(parts)
            for other in places.get(re.sub(r"\.[cm]?[jt]s$", "", base), []):
                mounted[(other, "")] = prefix
    return mounted


def _go_routes(file: str, text: str) -> list[_Route]:
    routes: list[_Route] = []
    groups = {name: prefix for name, prefix in re.findall(r"\b(\w+)\s*:?=\s*\w+\.Group\(\s*\"([^\"]*)\"", text)}
    for method, path in re.findall(r"\.(?:HandleFunc|Handle)\(\s*\"(?:([A-Z]+) )?[\w.-]{0,200}(/[^\"\n]{0,500})\"", text):
        clean = re.sub(r"\{(\w+)(?::[^}]*|\.\.\.)?\}|\{\$\}", lambda match: "{" + match.group(1) + "}" if match.group(1) else "", path)
        routes.append(_Route(method.lower() or "get", clean, file, about="" if method else "The method is a guess; the handler decides it."))
    for owner, method, path in re.findall(r"\b(\w+)\.(GET|POST|PUT|PATCH|DELETE|HEAD|Get|Post|Put|Patch|Delete|Head)\(\s*\"(/[^\"\n]{0,500})\"\s*,", text):
        if owner not in {"http", "client"}:
            routes.append(_Route(method.lower(), _colon(re.sub(r"\{(\w+):[^}]*\}", r"{\1}", _join(groups.get(owner, ""), path))), file))
    return routes


def _sinatra_routes(file: str, text: str) -> list[_Route]:
    if not re.search(r"\bsinatra\b|Sinatra::|< ?Roda|\bGrape::", text, re.IGNORECASE):
        return []
    return [
        _Route(method, _colon(path), file)
        for method, path in re.findall(r"^\s*(" + _HTTP + r")\s*\(?\s*['\"](/[^'\"\n]{0,500})['\"]\s*\)?.*?\bdo\b", text, re.MULTILINE)
    ]


def _laravel_routes(file: str, text: str) -> list[_Route]:
    base = "/api" if PurePosixPath(file).name == "api.php" else ""
    routes: list[_Route] = []
    for method, path in re.findall(r"Route::(" + _HTTP + r"|any)\(\s*['\"]([^'\"]*)['\"]", text):
        clean = re.sub(r"\{(\w+)(?::\w+)?\??\}", r"{\1}", path)
        for one in ("get", "post") if method == "any" else (method,):
            routes.append(_Route(one, _join(base, clean), file))
    for kind, path in re.findall(r"Route::(resource|apiResource)\(\s*['\"]([^'\"]+)['\"]", text):
        item = re.sub(r"[^A-Za-z0-9]", "_", path.strip("/").split("/")[-1]).rstrip("s") or "id"
        for method, end in (("get", ""), ("post", ""), ("get", f"{{{item}}}"), ("put", f"{{{item}}}"), ("delete", f"{{{item}}}")):
            routes.append(_Route(method, _join(base, path, end), file))
    return routes


# ---------------------------------------------------------------- the document

def _document(name: str, routes: list[_Route]) -> dict[str, Any]:
    paths: dict[str, Any] = {}
    used: set[str] = set()
    forms: dict[str, str] = {}
    for route in routes:
        path = re.sub(r"[\s\"']", "", route.path) or "/"
        path = forms.setdefault(re.sub(r"\{\w+\}", "{}", path), path)       # one form of a path, one spelling
        if re.search(r"[*()\\^$+]|\$\{", path) or route.method in paths.get(path, {}):
            continue
        placed = re.findall(r"\{(\w+)\}", path)
        base = re.sub(r"[^A-Za-z0-9]+", "_", f"{route.method}_{path}").strip("_")[:100]
        operation_id, number = base, 2
        while operation_id in used:
            operation_id, number = f"{base}_{number}", number + 1
        used.add(operation_id)
        parameters = [{"name": item, "in": "path", "required": True, "schema": {"type": route.types.get(item, "string")}} for item in placed]
        parameters += [
            {"name": item, "in": "query", "required": False, "schema": {"type": route.types.get(item, "string")}}
            for item in dict.fromkeys(route.query) if item not in placed
        ]
        operation: dict[str, Any] = {
            "operationId": operation_id, "summary": (route.about.split("\n")[0] or f"{route.method.upper()} {path}")[:120],
            "description": f"Found in {route.file}." + (f" {re.sub(chr(10), ' ', route.about)[:300]}" if route.about else ""),
            **({"parameters": parameters} if parameters else {}), "responses": {"default": {"description": "Not known from the source."}},
        }
        if route.method in {"post", "put", "patch"} and (route.body or route.uploads or route.has_body):
            properties = {item: {"type": "string"} if route.uploads else {} for item in dict.fromkeys(route.body)}
            properties |= {item: {"type": "string", "format": "binary"} for item in dict.fromkeys(route.uploads)}
            media = "multipart/form-data" if route.uploads else "application/json"
            operation["requestBody"] = {"content": {media: {"schema": {"type": "object", "properties": properties}}}}
        paths.setdefault(path, {})[route.method] = operation
    return {
        "openapi": "3.0.3",
        "info": {
            "title": name, "version": "0.0.0",
            "description": "Draft made from the source code. Check addresses, methods and values before you use it; answers and sign-in are not described.",
        },
        "x-lynewright-draft": True, "paths": paths,
    }


__all__ = ["openapi_for_web"]
