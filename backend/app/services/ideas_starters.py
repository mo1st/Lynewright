"""Starters: complete small products that a person fits to an idea by answering a few questions.

A starter is a folder in ``app/resources/app_starters`` (how to write one: ``templates/apps/README.md``).
Its files never change with the answers. The answers go into ``settings.json`` as plain data, so nothing
that a person or an AI writes can become program code. This module needs no database and no AI.
"""
from __future__ import annotations

from collections.abc import Callable
import copy
from functools import lru_cache
import importlib.util
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import available_timezones

import yaml

from app.services.platform_services import PlatformNotFoundError, PlatformValidationError

STARTER_FOLDER = Path(__file__).resolve().parents[1] / "resources" / "app_starters"
# Files that every app starter shares. An own program that builds on a starter keeps them as they are.
KIT_FILES = ("kit.py", "style.css", "page.js", "words.json")
LANGUAGES = [{"id": "en", "text": "English"}, {"id": "ar", "text": "العربية"}, {"id": "fr", "text": "Français"},
             {"id": "es", "text": "Español"}, {"id": "de", "text": "Deutsch"}, {"id": "", "text": "Another language"}]
MOST_SUGGESTIONS = 3
MAX_ANSWERS_BYTES = 500_000
_TEXT_LIMIT = {"text": 200, "long_text": 4000, "lines": 300, "list": 200, "url": 2000}
_LANGUAGE = re.compile(r"[a-z]{2,3}(-[A-Za-z0-9]{2,8})?")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]")


class AnswerProblems(PlatformValidationError):
    """What is still missing or wrong in a form, by question."""

    def __init__(self, problems: dict[str, str]) -> None:
        super().__init__(" ".join(problems.values()))
        self.problems = problems


# ---- reading the folder


@lru_cache(maxsize=1)
def _all() -> dict[str, dict[str, Any]]:
    common = yaml.safe_load((STARTER_FOLDER / "_common.yaml").read_text(encoding="utf-8"))
    found: dict[str, dict[str, Any]] = {}
    for path in sorted(STARTER_FOLDER.glob("*/starter.yaml")):
        item = yaml.safe_load(path.read_text(encoding="utf-8"))
        if item["id"] != path.parent.name or item["kind"] not in {"app", "line"}:
            raise ValueError(f"The starter {path.parent.name} is not valid.")
        app = item["kind"] == "app"
        item["questions"] = [*common["first"], *item["questions"], *(common["last"] if app else [])]
        if app:
            item["settings"] = {**common["settings"], **item["settings"]}
        found[item["id"]] = item
    return found


@lru_cache(maxsize=1)
def _words() -> dict[str, dict[str, str]]:
    return json.loads((STARTER_FOLDER / "kit" / "words.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def _formula() -> Any:
    """The calculator's own small parser, so that a formula is refused here and not in the finished app."""
    spec = importlib.util.spec_from_file_location("lynewright_starter_formula", STARTER_FOLDER / "calculator" / "formula.py")
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def _get(starter_id: str) -> dict[str, Any]:
    starter = _all().get(str(starter_id or ""))
    if starter is None:
        raise PlatformNotFoundError(f"There is no starter {str(starter_id)[:60]!r}.")
    return starter


def _local(value: Any, language: str) -> Any:
    """``@word`` is a text of the kit and ``{en: ..., ar: ...}`` a text in several languages."""
    language = language.split("-")[0].lower()
    if isinstance(value, str) and re.fullmatch(r"@[a-z_]+", value):
        words = _words()
        return words.get(language, {}).get(value[1:]) or words["en"][value[1:]]
    if isinstance(value, dict):
        if "en" in value and all(len(key) == 2 for key in value):
            return value.get(language, value["en"])
        return {key: _local(item, language) for key, item in value.items()}
    if isinstance(value, list):
        return [_local(item, language) for item in value]
    return value


def starters() -> list[dict[str, Any]]:
    """Every starter for a list to choose from."""
    return [{"id": item["id"], "name": item["name"], "about": item["about"], "kind": item["kind"], "needs": item.get("needs", []),
             "questions": questions(item["id"]), "examples": [{"id": preset["id"], "text": preset["text"]} for preset in item.get("presets", [])]} for item in _all().values()]


# ---- choosing by words


def _hits(text: str, words: dict[str, list[str]]) -> dict[str, set[str]]:
    """The words of a starter that the idea uses, by language. ``book*`` also finds booking and books."""
    found: dict[str, set[str]] = {}
    for language, entries in words.items():
        for entry in entries:
            word = str(entry).casefold()
            if language == "ar":
                hit = word in text  # Arabic joins short words such as "the" and "and" to the next one.
            else:
                hit = re.search(rf"(?<!\w){re.escape(word.rstrip('*'))}{'' if word.endswith('*') else r'(?!\w)'}", text) is not None
            if hit:
                found.setdefault(language, set()).add(word.rstrip("*"))
    return found


def language_of(text: str) -> str:
    """The language of a sentence as far as simple signs show it. English when nothing speaks for another one."""
    if re.search(r"[\u0600-\u06ff]", text):
        return "ar"
    small = {"fr": "je veux un une des pour les mes avec notre qui est et mon ma nos sur dans", "de": "ich möchte ein eine für und meine der die das mit unser wir von einen soll",
             "es": "quiero un una para los las con mis mi que y nuestro del una por", "en": "i want a an the for my with and to of our that need people"}
    tokens = re.findall(r"\w+", text.casefold())
    score = {language: sum(token in words.split() for token in tokens) for language, words in small.items()}
    best = max(score, key=lambda language: (score[language], language == "en"))
    return best if score[best] else "en"


def suggest(text: str) -> list[dict[str, Any]]:
    """The starters whose words fit the idea best. ``fit`` says "clear" only when nothing else comes near."""
    text, scored = " ".join(str(text or "").casefold().split()), []
    for item in _all().values():
        strong, weak = _hits(text, item.get("strong", {})), _hits(text, item.get("words", {}))
        strong_words, weak_words = (set().union(*found.values()) if found else set() for found in (strong, weak))
        score = 3 * len(strong_words) + len(weak_words - strong_words)
        if score:
            preset = max(item.get("presets", []), key=lambda entry: len(_flat(_hits(text, entry["words"]))), default=None)
            if preset is not None and not _flat(_hits(text, preset["words"])):
                preset = None
            scored.append((score, item, preset))
    scored.sort(key=lambda entry: -entry[0])
    language = language_of(text)
    second = scored[1][0] if len(scored) > 1 else 0
    return [{"id": item["id"], "name": item["name"], "about": item["about"], "kind": item["kind"], "example": preset["id"] if preset else "", "language": language,
             "fit": "clear" if place == 0 and score >= 3 and score >= 2 * second else "maybe"}
            for place, (score, item, preset) in enumerate(scored[:MOST_SUGGESTIONS])]


def _flat(found: dict[str, set[str]]) -> set[str]:
    return set().union(*found.values()) if found else set()


# ---- the form


def defaults(starter_id: str, *, language: str = "en", example: str = "") -> dict[str, Any]:
    """The answers that are there before a person changes anything."""
    starter = _get(starter_id)
    preset = next((item for item in starter.get("presets", []) if item["id"] == example), None)
    answers = {item["id"]: _local(copy.deepcopy(item["default"]), language) for item in starter["questions"] if "default" in item}
    if preset:
        answers |= _local(copy.deepcopy(preset["answers"]), language)
    if any(item["id"] == "language" for item in starter["questions"]):
        answers["language"] = language
    return answers


def questions(starter_id: str, filled: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """The form as data. A question with ``more`` is optional and can stay folded. ``filled`` is what stands in the form now."""
    result = []
    values = filled if filled is not None else defaults(starter_id)
    for item in _get(starter_id)["questions"]:
        entry = {key: item[key] for key in ("id", "text", "type", "help", "example", "choices", "columns", "least", "most", "min", "max", "limit", "when", "of") if key in item}
        entry |= {"required": _is_required(item), "more": bool(item.get("more"))}
        if (value := values.get(item["id"])) not in (None, "", []) and not (isinstance(value, str) and "{{" in value):
            entry["default"] = value  # A text such as {{name}} is filled in when the answers are checked.
        if item["type"] == "language":
            entry["choices"] = LANGUAGES
        result.append(entry)
    return result


def _is_required(item: dict[str, Any]) -> bool:
    return bool(item.get("required") or item["id"] == "name")


def _text(value: Any, item: dict[str, Any], kind: str) -> str:
    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError("must be a text")
    text = _CONTROL.sub("", str(value).replace("\r\n", "\n")).strip()
    if kind != "long_text":
        text = " ".join(text.split())
    limit = int(item.get("limit") or _TEXT_LIMIT.get(kind, 200))
    if len(text) > limit:
        raise ValueError(f"is too long: at most {limit} characters")
    return text


def _number(value: Any, item: dict[str, Any]) -> int | float | None:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        value = value.strip().translate(str.maketrans("٠١٢٣٤٥٦٧٨٩٫", "0123456789."))
        value = value.replace(",", ".") if value.count(",") == 1 and "." not in value else value
        try:
            value = float(value)
        except ValueError as exc:
            raise ValueError("must be a number") from exc
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not abs(value) < 1e15:
        raise ValueError("must be a number")
    if float(value).is_integer():
        value = int(value)
    elif item.get("whole"):
        raise ValueError("must be a whole number")
    if "min" in item and value < item["min"]:
        raise ValueError(f"must be at least {item['min']}")
    if "max" in item and value > item["max"]:
        raise ValueError(f"must be at most {item['max']}")
    return value


def _url(value: Any, item: dict[str, Any]) -> str:
    text = _text(value, item, "url")
    if not text:
        return ""
    try:
        parts = urlsplit(text)
        fits = parts.scheme in {"http", "https"} and bool(parts.hostname) and not parts.username and parts.port != 0 and " " not in text
    except ValueError:
        fits = False
    if not fits:
        raise ValueError("must be a whole web address that begins with https://")
    return text


def _pieces(value: Any) -> list[Any]:
    if value in (None, ""):
        return []
    if isinstance(value, str):
        return re.split(r"[\n,;،؛]", value)
    if not isinstance(value, list):
        raise ValueError("must be a list")
    return value


def _value(value: Any, item: dict[str, Any]) -> Any:
    """One answer in its checked form. ValueError carries the end of a sentence."""
    kind = item["type"]
    if kind in {"text", "long_text"}:
        return _text(value, item, kind)
    if kind == "number":
        return _number(value, item)
    if kind == "url":
        return _url(value, item)
    if kind == "yes_no":
        if value in (None, "") or isinstance(value, bool):
            return bool(value)
        if str(value).strip().casefold() in {"yes", "true", "1", "on", "no", "false", "0", "off"}:
            return str(value).strip().casefold() in {"yes", "true", "1", "on"}
        raise ValueError("must be yes or no")
    if kind in {"choice", "choices"}:
        known = [entry["id"] for entry in item["choices"]]
        chosen = [value] if kind == "choice" else _pieces(value)
        chosen = [str(entry).strip() for entry in chosen if entry not in (None, "")]
        if any(entry not in known for entry in chosen):
            raise ValueError(f"must be one of: {', '.join(known)}")
        return (chosen[0] if chosen else "") if kind == "choice" else [entry for entry in known if entry in chosen]
    if kind in {"lines", "list"}:
        parts = value.split("\n") if kind == "lines" and isinstance(value, str) else _pieces(value)
        checked = [_url(part, item) if item.get("of") == "url" else _text(part, item, kind) for part in parts]
        return list(dict.fromkeys(part for part in checked if part))
    text = _text(value, item, "text")
    if not text:
        return ""
    if kind == "colour" and not re.fullmatch(r"#[0-9a-fA-F]{6}", text):
        raise ValueError("must be a colour such as #2f6f5e")
    if kind == "language" and not _LANGUAGE.fullmatch(text):
        raise ValueError("must be a short language name such as en or pt-BR")
    if kind == "time" and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", text):
        raise ValueError("must be a time such as 09:30")
    if kind == "timezone" and text not in available_timezones():
        raise ValueError("must be a time zone such as UTC or Europe/Paris")
    return text


def _table(value: Any, item: dict[str, Any]) -> list[dict[str, Any]]:
    if value in (None, ""):
        return []
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ValueError("must be a list of rows")
    known, result = {column["id"]: column for column in item["columns"]}, []
    for number, row in enumerate(value, 1):
        if unknown := sorted(set(row) - set(known)):
            raise ValueError(f"has no column {str(unknown[0])[:40]!r}")
        if not any(entry not in (None, "", [], False) for key, entry in row.items() if known[key]["type"] not in {"choice", "yes_no"}):
            continue  # An empty line of the form
        checked = {}
        for key, column in known.items():
            try:
                checked[key] = _value(row[key] if row.get(key) not in (None, "") else copy.deepcopy(column.get("default")), column)
            except ValueError as exc:
                raise ValueError(f'has a problem in row {number}: "{column["text"]}" {exc}') from exc
            if column.get("required") and checked[key] in ("", None, []):
                raise ValueError(f'needs "{column["text"]}" in row {number}')
        result.append(checked)
    return result


def check_answers(starter_id: str, answers: dict[str, Any] | None, *, language: str = "", example: str = "") -> dict[str, Any]:
    """All answers in their checked form: what is missing gets its default, and what is wrong is named by question."""
    starter, given = _get(starter_id), answers if answers is not None else {}
    if not isinstance(given, dict):
        raise PlatformValidationError("The answers are a list of names and values.")
    known = {item["id"] for item in starter["questions"]}
    if unknown := sorted(str(key) for key in given if key not in known):
        raise PlatformValidationError(f"This starter has no question {unknown[0][:60]!r}.")
    try:
        if len(json.dumps(given, ensure_ascii=False).encode()) > MAX_ANSWERS_BYTES:
            raise PlatformValidationError("The answers are too long together.")
    except (TypeError, ValueError) as exc:
        raise PlatformValidationError("The answers must be plain texts, numbers and lists.") from exc
    chosen = str(given.get("language") or language or "en")
    before = defaults(starter_id, language=chosen if _LANGUAGE.fullmatch(chosen) else "en", example=example)
    result: dict[str, Any] = {}
    problems: dict[str, str] = {}
    for item in starter["questions"]:
        key = item["id"]
        value = given[key] if key in given and given[key] is not None else before.get(key)
        if item.get("more") and value == "" and item["type"] in {"text", "long_text", "number", "colour"}:
            value = before.get(key)  # An optional field that was emptied goes back to what is usual.
        if isinstance(value, str) and (match := re.fullmatch(r"\{\{(\w+)\}\}", value)) and key not in given:
            value = result.get(match.group(1), "")
        try:
            result[key] = _table(value, item) if item["type"] == "table" else _value(value, item)
            size = len(result[key]) if isinstance(result[key], list) else None
            if result[key] in ("", None, []) and (_is_required(item) or (size is not None and item.get("least"))):
                raise ValueError("is still missing")
            if size is not None and size < item.get("least", 0):
                raise ValueError(f"needs at least {item['least']}")
            if size is not None and size > item.get("most", 1000):
                raise ValueError(f"can have at most {item['most']}")
            if starter["kind"] == "line" and "{{" in json.dumps(result[key], ensure_ascii=False):
                raise ValueError("must not contain {{")
        except ValueError as exc:
            problems[key] = f'"{item["text"]}" {exc}.'
    if not result.get("title", True) and result.get("name"):
        result["title"] = result["name"]
        problems.pop("title", None)
    if not problems:
        for rule in starter.get("rules", []):
            _RULES[rule["rule"]](rule, result, problems)
    if problems:
        raise AnswerProblems(problems)
    return result


# ---- rules between answers


def _say(rule: dict[str, Any], usual: str, row: dict[str, Any]) -> str:
    return re.sub(r"\{(\w+)\}", lambda match: str(row.get(match.group(1), "")), rule.get("say") or usual)


def _different(rule: dict[str, Any], answers: dict[str, Any], problems: dict[str, str]) -> None:
    seen: set[str] = set()
    for row in answers[rule["table"]]:
        name = str(row[rule["column"]]).casefold()
        if name in seen:
            problems[rule["table"]] = f'"{row[rule["column"]]}" is there twice. Give each one its own name.'
        seen.add(name)


def _at_most(rule: dict[str, Any], answers: dict[str, Any], problems: dict[str, str]) -> None:
    if sum(row[rule["column"]] == rule["value"] for row in answers[rule["table"]]) > rule["count"]:
        problems[rule["table"]] = rule["say"]


def _needs(rule: dict[str, Any], answers: dict[str, Any], problems: dict[str, str]) -> None:
    for row in answers[rule["table"]]:
        if row[rule["column"]] == rule["value"] and not row[rule["other"]]:
            problems[rule["table"]] = _say(rule, "Something is missing.", row)


def _one_of(rule: dict[str, Any], answers: dict[str, Any], problems: dict[str, str]) -> None:
    for row in answers[rule["table"]]:
        value, options = row[rule["column"]], row[rule["other"]]
        if value and options:
            fitting = next((option for option in options if option.casefold() == value.casefold()), None)
            if fitting is None:
                problems[rule["table"]] = _say(rule, "An answer does not fit.", row)
            else:
                row[rule["column"]] = fitting


def _member(rule: dict[str, Any], answers: dict[str, Any], problems: dict[str, str]) -> None:
    if answers[rule["question"]] not in answers[rule["other"]]:
        answers[rule["question"]] = ""


def _named(rule: dict[str, Any], answers: dict[str, Any], problems: dict[str, str]) -> None:
    """Every field gets a name that a formula can use."""
    taken = set(_formula().FUNCTIONS)
    for row in answers[rule["table"]]:
        name = re.sub(r"\W+", "_", str(row[rule["column"]] or row[rule["from"]]).casefold()).strip("_") or "field"
        name = f"n{name}" if name[0].isdigit() else name
        count, base = 1, name
        while name in taken:
            count += 1
            name = f"{base}_{count}"
        taken.add(name)
        row[rule["column"]] = name


def _formulas(rule: dict[str, Any], answers: dict[str, Any], problems: dict[str, str]) -> None:
    fields = answers[rule["names"]]
    # People write the names as they read them ("Room length"); the parser knows them as one word.
    labels = {" ".join(row["label"].casefold().split()): row["name"] for row in fields}
    pattern = re.compile("|".join(rf"(?<!\w){re.escape(label)}(?!\w)" for label in sorted(labels, key=len, reverse=True)))
    for row in answers[rule["table"]]:
        text = " ".join(row[rule["column"]].split())
        text = pattern.sub(lambda match: labels[match.group(0)], text.casefold()) if labels else text
        try:
            _formula().Formula(text, {item["name"] for item in fields})
        except _formula().FormulaError as exc:
            problems[rule["table"]] = f'The formula of "{row["label"]}" does not work. {exc}'
        row[rule["column"]] = text


def _code_name(rule: dict[str, Any], answers: dict[str, Any], problems: dict[str, str]) -> None:
    where = rule.get("table") or rule["question"]
    rows = answers[where] if rule.get("table") else [answers]
    key, seen = rule.get("column") or rule["question"], set()
    for row in rows:
        name = re.sub(r"[\s-]+", "_", str(row[key]).strip().lower())
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", name) or name in {"id", "created_at", "updated_at", "search", "limit", "offset"} or name in seen:
            problems[where] = f'"{str(row[key])[:40]}" cannot be used as a name. Use an own word of English letters, for example price.'
        seen.add(name)
        row[key] = name


_RULES: dict[str, Callable[[dict[str, Any], dict[str, Any], dict[str, str]], None]] = {
    "different": _different, "at_most": _at_most, "needs": _needs, "one_of": _one_of, "member": _member, "named": _named, "formula": _formulas, "code_name": _code_name,
}


# ---- the finished product


def _filled(template: Any, answers: dict[str, Any], *, marked: bool) -> Any:
    """Put answers into a template. A text that is only a placeholder keeps the type of the answer."""
    pattern = r"\{\{answer:(\w+)(?:\|(\w+))?\}\}" if marked else r"\{\{(\w+)(?:\|(\w+))?\}\}"

    def put(name: str, way: str | None) -> Any:
        value = answers[name]
        if way == "pairs":
            return {row["key"]: row["value"] for row in value}
        if way == "labels":
            return [{"label": entry} for entry in value]
        if way == "seconds":
            return int(value * 3600)
        return copy.deepcopy(value)

    if isinstance(template, str):
        if match := re.fullmatch(pattern, template):
            return put(match.group(1), match.group(2))
        return re.sub(pattern, lambda match: str(put(match.group(1), match.group(2))), template)
    if isinstance(template, dict):
        return {key: _filled(item, answers, marked=marked) for key, item in template.items()}
    if isinstance(template, list):
        return [_filled(item, answers, marked=marked) for item in template]
    return template


def _read_folder(*folders: str) -> dict[str, str]:
    return {path.name: path.read_text(encoding="utf-8") for folder in folders for path in sorted((STARTER_FOLDER / folder).iterdir())
            if path.is_file() and path.name != "starter.yaml"}


def kit_files() -> dict[str, str]:
    """What every app starter shares: pages, forms, the private area and the database."""
    return _read_folder("kit")


def own_files(starter_id: str) -> dict[str, str]:
    """The program of one starter, without the shared kit."""
    return _read_folder(_get(starter_id)["id"])


def starter_files(starter_id: str, answers: dict[str, Any] | None) -> dict[str, str]:
    """The complete files of an app: the fixed program and the answers as plain data."""
    starter = _get(starter_id)
    if starter["kind"] != "app":
        raise PlatformValidationError(f"{starter['name']} is a production line and not an app.")
    settings = _filled(starter["settings"], check_answers(starter_id, answers), marked=False)
    settings["about"] = str(settings.get("intro") or "")[:200]
    return kit_files() | own_files(starter_id) | {"settings.json": json.dumps(settings, ensure_ascii=False, indent=2) + "\n"}


def starter_line(starter_id: str, answers: dict[str, Any] | None) -> dict[str, Any]:
    """A production line with its schedule, ready for the check before saving."""
    starter = _get(starter_id)
    if starter["kind"] != "line":
        raise PlatformValidationError(f"{starter['name']} is an app and not a production line.")
    checked = check_answers(starter_id, answers)
    return {"name": checked["name"], "definition": _filled(starter["definition"], checked, marked=True), "rule": _filled(starter.get("rule"), checked, marked=True),
            "first_run": bool(starter.get("first_run")), "plan": _filled(starter.get("plan", []), checked, marked=False), "needs": copy.deepcopy(starter.get("needs", []))}


def starter_checks(starter_id: str, answers: dict[str, Any] | None) -> list[dict[str, Any]]:
    """What must be true when the app runs."""
    return _filled(_get(starter_id).get("checks", []), check_answers(starter_id, answers), marked=False)


def starter_kind(starter_id: str) -> str:
    return str(_get(starter_id)["kind"])


def starter_about(starter_id: str) -> str:
    return " ".join(str(_get(starter_id)["about"]).split())


def starter_speaks(starter_id: str) -> dict[str, str]:
    """How other programs talk to the app, when it offers more than pages."""
    starter = _get(starter_id)
    return {"speaks": starter["speaks"], "speaks_path": starter["description_path"]} if starter.get("speaks") == "openapi" else {}


def usable_answers(starter_id: str, answers: Any, *, language: str = "", example: str = "") -> tuple[dict[str, Any], dict[str, str]]:
    """The answers that can be used, and what a person still has to say. For answers that were guessed."""
    known = {item["id"] for item in _get(starter_id)["questions"]}
    kept = {key: value for key, value in answers.items() if key in known} if isinstance(answers, dict) else {}
    while True:
        try:
            check_answers(starter_id, kept, language=language, example=example)
            return kept, {}
        except AnswerProblems as exc:
            wrong = [key for key in exc.problems if key in kept]
            if not wrong:
                return kept, exc.problems
            for key in wrong:
                del kept[key]


def overview(starter_id: str, answers: dict[str, Any]) -> list[str]:
    """The answers that shape the product, each in one short sentence."""
    lines = []
    for item in _get(starter_id)["questions"]:
        value = answers.get(item["id"])
        if item.get("more") or item["id"] in {"name", "language"} or value in (None, "", [], False):
            continue
        if item["type"] == "table":
            first = item["columns"][0]["id"]
            shown = ", ".join(str(row[first]) for row in value[:8]) + (f" and {len(value) - 8} more" if len(value) > 8 else "")
        elif item["type"] in {"choice", "choices"}:
            names = {entry["id"]: entry["text"] for entry in item["choices"]}
            shown = ", ".join(str(names[entry]) for entry in (value if isinstance(value, list) else [value]))
        else:
            shown = "yes" if value is True else ", ".join(map(str, value)) if isinstance(value, list) else str(value)
        shown = " ".join(shown.split())
        lines.append(f"{item['text']}{'' if item['text'][-1] in '?.' else ':'} {shown[:160]}{'…' if len(shown) > 160 else ''}")
    return lines


def starter_name(starter_id: str) -> str:
    return str(_get(starter_id)["name"])


def starter_needs(starter_id: str) -> list[dict[str, Any]]:
    """The operations that a line starter cannot do without."""
    return copy.deepcopy(_get(starter_id).get("needs", []))
