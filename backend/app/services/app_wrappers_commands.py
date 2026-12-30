# SPDX-License-Identifier: AGPL-3.0-or-later
"""Makes safe ``AppCommand`` entries from a program's help text, without AI.

The rules only use words that programs of every kind share. When the text leaves something open, the
command is still offered but switched off, so a person decides.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from execution_contracts.apps import AppCommand

from app.services.app_command_words import CommandInputError, RESERVED, check_command
from app.services.app_wrappers_help import (
    HelpArgument, HelpOption, HelpPage, HelpUsage, clean_text, read_help, split_name, value_choices,
)

MAX_COMMANDS = 64
MAX_HELP_CALLS = 96
MAX_DEPTH = 3
MAX_PARAMS = 120
MAX_ARGUMENTS = 40
MAX_INPUTS = 8
DEFAULT_LIMITS = {"timeout_seconds": 300, "max_output_bytes": 10_000_000, "max_concurrent_jobs": 2}
DEFAULT_INPUT_BYTES = 20_000_000
FILE_NAME_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}"

# ---------------------------------------------------------------- what is not offered

_NEVER_COMMANDS = {"help", "completion", "completions", "complete", "version", "man", "autocomplete", "shell-completion"}
_ENDLESS_COMMANDS = {
    "serve", "server", "watch", "daemon", "dev", "listen", "monitor", "top", "attach", "repl", "shell", "console", "tui", "gui",
    "ui", "studio", "proxy", "tail", "follow", "interactive", "app-server", "start-server", "runserver", "agents",
}
_ACCOUNT_COMMANDS = {"login", "logout", "auth", "signin", "signup", "signout", "adduser", "token"}
_UPDATE_COMMANDS = {"update", "upgrade", "self-update", "selfupdate", "self-upgrade", "self", "uninstall"}
_REMOVE_COMMANDS = {"delete", "del", "remove", "rm", "rmi", "prune", "purge", "destroy", "drop", "wipe", "clean", "reset", "erase", "kill", "unpublish"}
_ENDLESS_TEXT = re.compile(
    r"\b(?:start|launch|run)(?:s)? (?:an? |the )?(?:\w+ ){0,3}(?:server|daemon|repl|shell)\b|\binteractive (?:shell|mode|session)\b"
    r"|\b(?:built-in|local) web ?server\b|\bkeep(?:s)? running\b|\bopens? .{0,30}\b(?:browser|editor|window)\b",
    re.IGNORECASE,
)
_SKIP_OPTIONS = re.compile(
    r"^(?:help(?:-.*)?|long-help|usage|version|version-.*|licen[sc]e|copyright|man(?:ual)?|watch(?:-.*)?|serve|daemon(?:ize)?|"
    r".*completions?|completion-.*|(?:self-?)?up(?:date|grade)|gen(?:erate)?-man)$",
    re.IGNORECASE,
)
_SKIP_SWITCHES = re.compile(r"^(?:interactive|server|follow|repl|tui|gui|ui|edit|editor|browser|web)$", re.IGNORECASE)
_HELP_TEXT = re.compile(
    r"^\W*(?:(?:show|print|display|output|displays|prints|shows|report|give)s?\s+)?(?:(?:this|the|its|short|brief|more|long|programs?'?|our|\w+'s)\s+)*"
    r"(?:help|version|usage|licen[sc]e|copyright|manual)\b(?!\s*(?:control|of (?!the program|this)|to use|string|constraint))",
    re.IGNORECASE,
)
_ENDLESS_OPTION_TEXT = re.compile(
    r"\bwatch (?:for|files|the|mode|input)|\bre-?(?:run|build|load)s?\b.{0,20}\bon change|\binteractive(?:ly)?\b|\bas a daemon\b|\bin the background\b"
    r"|\bweb ?server\b|\bopens? .{0,30}\b(?:browser|editor)\b|(?<!not )(?<!n't )(?<!without )\bprompt (?:for|before)\b",
    re.IGNORECASE,
)
_WATCHED = re.compile(r"\bwatch|\bin the background\b|\bas a daemon\b", re.IGNORECASE)
_SECRET = re.compile(
    r"(?:^|[-_.])(?:password|passwd|passphrase|secret|token|api-?key|access-?key|private-?key|credentials?|bearer|auth|creds)(?:$|[-_.])", re.IGNORECASE,
)

# ---------------------------------------------------------------- kinds of values

_INTEGER = {"int", "integer", "int32", "int64", "uint", "uint32", "uint64", "count", "integer range", "port", "ints", "uints"}
_MAYBE_NUMBER = {"n", "num", "number", "digits", "lines", "cols", "ms", "millis", "milliseconds", "nn", "workers", "jobs", "threads", "processes", "retries"}
_NUMBER = {"float", "double", "decimal", "float64", "float32", "real", "float range", "percent", "ratio", "floats", "single", "seconds", "secs", "sec"}
_WHOLE = re.compile(r"\b(?:lines?|columns?|characters|bytes|digits|pixels|files|threads|items|rows|pages|spaces|records)\b", re.IGNORECASE)
_LIST = {"strings", "stringarray", "stringslice", "ints", "uints", "floats", "stringtostring"}
_FILE_WORDS = {
    "file", "files", "filename", "filenames", "filepath", "infile", "outfile", "input", "path", "paths", "pathname", "src", "source",
    "sources", "image", "images", "video", "audio", "document", "archive", "pdf", "csv", "json", "yaml", "xml", "html", "picture",
    "patchfile", "tarball", "zipfile", "wheel", "notebook", "photo", "song", "ifile", "ofile", "fname", "inputs",
}
_STRONG_FILE = {"file", "files", "filename", "filenames", "filepath", "infile", "outfile", "pathname", "patchfile", "tarball", "zipfile", "ifile", "ofile", "fname"}
_FOLDER_WORDS = {"dir", "dirs", "directory", "directories", "folder", "folders", "outdir", "indir", "exdir", "dirname", "docroot"}
_OUTPUT_WORDS = {"output", "out", "outfile", "outdir", "dest", "destination", "ofile", "outputs", "exdir", "outputfile", "outpath", "outputdir"}
_INPUT_WORDS = {"input", "infile", "in", "src", "source", "sources", "ifile", "inputs", "indir", "old", "from"}
_WRITES = re.compile(
    r"^\W*(?:(?:optional|also|name of|path (?:to|of|for)|the|a|an|file|filename|directory|folder|where|which|and)\s+)*(?:to\s+)?"
    r"(?:write|writes|save|saves|store|stores|output|outputs|place|put|export|dump|destination|generated|resulting|result|extract (?:\w+ )?(?:in)?to)\b"
    r"|\b(?:write|save|store|export|dump|output|redirect)\w* (?:[\w()'/]+ ){0,6}(?:to|in|into) (?:this |the |a |an |given |specified |<)*(?:file|path|directory|folder|dir|out\w*|dest\w*)",
    re.IGNORECASE,
)
_NO_FILE_NAMES = {
    "mode", "format", "level", "type", "size", "encoding", "glob", "globs", "pattern", "patterns", "count", "limit", "style", "prefix", "suffix",
    "separator", "delimiter", "template", "color", "colour", "width", "url", "name", "id", "age", "version", "date", "regex", "ext", "extension", "extensions",
}
_SEVERAL_TEXT = re.compile(r"\bcomma[- ]separated|\bglobs?\b|\bpatterns?\b|\bregular expressions?\b|\bnamespace\b", re.IGNORECASE)
_NOT_A_FILE = re.compile(r"\b(?:format|style|mode|width|encoding|separator|delimiter|level|colou?r|type|prefix|suffix|template|verbosity|template)\b", re.IGNORECASE)
_FILE_TEXT = re.compile(r"\b(?:file|files|filename|document|image|video|archive|spreadsheet)\b", re.IGNORECASE)
_PATH_TEXT = re.compile(r"\bpath (?:to|of)\b", re.IGNORECASE)
_FOLDER_TEXT = re.compile(r"\b(?:director(?:y|ies)|folders?)\b", re.IGNORECASE)
_REPEATS = re.compile(
    r"\b(?:can|may|could) be (?:\w+ )?(?:used|given|specified|provided|passed|repeated|supplied|set) ?(?:multiple times|more than once|several times|repeatedly|many times)?"
    r"|\brepeatable\b|\bmultiple times\b|\bmore than once\b|\bmulti-allowed\b|\brepeat (?:this|the|to|for)\b|\bmultiple uses\b|\bone or more times\b", re.IGNORECASE,
)
_COUNTED = re.compile(r"(?:(?<![\w-])-(\w)\1{1,3}\b|\b(?:can|may|could) be repeated\b|\brepeatable\b|\brepeat (?:for|to)\b|\bmultiple times|\bspecify twice|additive|\bonce: .{0,300}\btwice\b|\bup to \w+ times|\bmore than once|\bcan be used \w+ times)", re.IGNORECASE)
_TAG = re.compile(r"\[(boolean|string|number|array|count)(?:\s*\|\s*\w+)*\]")


def _words(text: str) -> set[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    found = {word.lower() for word in re.findall(r"[A-Za-z]+", spaced)}
    for word in list(found):
        if (match := re.fullmatch(r"(\w{2,})(files?|path|dir)", word)) and word != "profile":
            found |= set(match.groups())        # inputfile, outputdir
    return found | {re.sub(r"[^a-z]", "", text.lower())}


def _repeats(about: str) -> bool:
    match = _REPEATS.search(about)
    return bool(match) and bool(re.search(r"times|once|repeat|multi", match.group(0), re.IGNORECASE))


def _default(about: str) -> str | None:
    """The default as the text writes it."""
    about = " ".join(about.split())
    match = re.search(r"[\[(]\s*(?:the\s+)?defaults?(?:\s+(?:is|to|value(?:\s+is)?))?\s*[:=]?\s+\"([^\"]*)\"|[\[(]\s*(?:the\s+)?defaults?(?:\s+(?:is|to|value(?:\s+is)?))?\s*(?:[:=]\s*|\s+)([^\])]{0,400})[\])]", about, re.IGNORECASE)
    if match:
        text = match.group(1) if match.group(1) is not None else re.split(r";\s", match.group(2))[0]
    else:
        match = re.search(r"\bdefaults?(?:\s+value)?(?:\s+is|\s+to|\s*:|\s*=)\s+(?:\"([^\"]*)\"|'([^']*)'|`([^`]*)`|([^\s;,)\]]+))", about, re.IGNORECASE)
        if not match:
            return None
        text = next(item for item in match.groups() if item is not None)
        if match.group(4):
            text = text.rstrip(".")
            if not re.match(r"[+-]?\d", text) and re.match(r"\s+\w", about[match.end():]) and not about[match.end() - 1] in ".;,":
                return None     # "default is the first line"
    quoted = match.group(1) is not None or text.strip()[:1] in "\"'`"
    text = text.strip().strip("\"'`")
    return text if quoted or len(text.split()) < 2 else None       # "all of them" is no value


def _range(about: str, number: bool) -> tuple[float | None, float | None]:
    """Limits that the text gives for a number."""
    value = r"([+-]?\d{1,40}(?:\.\d{1,40})?)"
    if match := re.search(value + r"\s*<(=?)\s*x\s*<(=?)\s*" + value, about):
        low, high = float(match.group(1)), float(match.group(4))
        return low if match.group(2) or number else low + 1, high if match.group(3) or number else high - 1
    if match := re.search(r"\bx\s*(>=?|<=?)\s*" + value, about):
        limit = float(match.group(2))
        limit += 0 if "=" in match.group(1) or number else (1 if match.group(1) == ">" else -1)
        return (limit, None) if match.group(1)[0] == ">" else (None, limit)
    for pattern in (
        r"\bbetween\s+" + value + r"\s+(?:and|to)\s+" + value, r"\bfrom\s+" + value + r"\s+to\s+" + value,
        r"[\[(]\s*(?:range:?\s*)?" + value + r"\s*(?:-|–|\.\.=?|\.\.\.|to|,)\s*" + value + r"\s*[\])]",
        r"\brange:?\s+(?:is\s+)?" + value + r"\s*(?:-|–|\.\.=?|to)\s*" + value, r"(?<![\w.])" + value + r"\s?\.\.=?\s?" + value + r"(?![\w.])",
    ):
        if (match := re.search(pattern, about, re.IGNORECASE)) and float(match.group(1)) < float(match.group(2)):
            return float(match.group(1)), float(match.group(2))
    low = re.search(r"\bmin(?:imum)?(?:\s+(?:is|value))?\s*[:=]?\s*" + value + r"\b", about, re.IGNORECASE)
    high = re.search(r"\bmax(?:imum)?(?:\s+(?:is|value))?\s*[:=]?\s*" + value + r"\b", about, re.IGNORECASE)
    return float(low.group(1)) if low else None, float(high.group(1)) if high else None


def _listed_choices(lines: list[str]) -> list[str]:
    """Choices that stand in the text: ``[possible values: a, b]``, ``(choices: "a", "b")``, ``{a|b}`` or a list below."""
    about = " ".join(lines)
    for place, line in enumerate(lines):
        if re.search(r"possible values:?$", line, re.IGNORECASE):
            below = [re.match(r"-\s+([\w.+-]+)(?::|$)", item) for item in lines[place + 1:]]
            found = [item.group(1) for item in below if item]
            if found:
                return found
    match = re.search(r"[\[(](?:possible values|choices|allowed(?: values)?|valid values|one of|options|values):?\s+([^\])\s][^\])]*)[\])]", about, re.IGNORECASE) \
        or re.search(r"\b(?:must be one of|one of|possible values(?: are)?|allowed values(?: are)?|valid values(?: are)?|valid choices(?: are)?):\s*([^.;()\[\]]+)(?:[.;()\[]|$)", about, re.IGNORECASE)
    if match:
        listed = re.split(r"[,;]\s*defaults?\b", match.group(1), flags=re.IGNORECASE)[0]
        parts = [part.strip().strip("\"'`") for part in re.split(r",\s*(?:or\s+|and\s+)?|\s*\|\s*|\s+or\s+", listed.strip())]
        if len(parts) > 1 and all(re.fullmatch(r"[\w.+:/@*-]{1,60}", part) and part.lower() not in {"etc", "..."} and ".." not in part for part in parts):
            return list(dict.fromkeys(parts))
    for pattern in (
        r"\bone of ((?:[\w.+-]+, ){2,}(?:or |and )?[\w.+-]+)",                       # one of a, b, c
        r"(?<!example )(?<!as )(?<!like )((?:([\"'])[\w.+-]+\2, ){0,60}([\"'])[\w.+-]+\3,? or ([\"'])[\w.+-]+\4)\W*(?:$|[\[(])",      # "light" or "dark"
        r"\w \(((?:[a-z][\w+-]*, )+(?:or )?[a-z][\w+-]*)\)\W*$",                     # Output format (html, text)
    ):
        if match := re.search(pattern, about):
            parts = [part.strip("\"'") for part in re.split(r",? or |, (?:and )?", match.group(1))]
            if not {"etc", "eg", "or", "and"} & set(parts):
                return list(dict.fromkeys(parts))
    if match := re.search(r"\{[\w.+-]+(?:[|,][\w.+-]+)+\}", about):
        return value_choices(match.group(0))
    return []


# ---------------------------------------------------------------- one value

def _number_text(value: float | None) -> int | float | None:
    return None if value is None else int(value) if float(value).is_integer() else value


def _typed(kind: str, text: str) -> Any:
    try:
        if kind == "integer":
            return int(text)
        if kind == "number":
            value = float(text)
            return int(value) if value.is_integer() else value
    except (ValueError, OverflowError):
        return None
    if kind == "boolean":
        return {"true": True, "false": False}.get(text.lower())
    return text if text and len(text) <= 200 and not re.search(r"[\x00-\x1f]", text) else None


def _value_spec(value: str, about: str, lines: list[str]) -> dict[str, Any]:
    """Type, choices, limits and default of one value."""
    plain = split_name(value).lower()
    tag = _TAG.search(about)
    choices = value_choices(value) or _listed_choices(lines)
    default = _default(about)
    if choices:
        lower = {item.lower() for item in choices}
        if lower <= {"true", "false"}:
            spec: dict[str, Any] = {"type": "boolean"}
        else:
            spec = {"type": "enum", "enum": choices[:200]}
    elif plain in {"bool", "boolean"}:
        spec = {"type": "boolean"}
    elif plain in _INTEGER or value.strip("<>").lower() == "+int":
        spec = {"type": "integer"}
    elif plain in _MAYBE_NUMBER | {"number", "width", "height"} and value.strip("<>")[:1].isalpha() and (_WHOLE.search(about) or plain in _MAYBE_NUMBER and re.fullmatch(r"\d+", default or "")) \
            and not re.search(r"\bsuffix(?:es)? (?!of)|\bmultiplier|%|\bpercent", about):
        spec = {"type": "integer"}
    elif plain in _NUMBER or (tag and tag.group(1) == "number") or plain == "number" or re.search(r"\bin (?:milli)?seconds\b", about):
        spec = {"type": "number"}
    elif re.search(r"\bsuffix|\bmultiplier|\[[KMGkmg]+\]|\bunits?\b|\be\.g\. ?\d+[a-z]", about) or re.match(r"[<]?[\[+-]", value):
        spec = {"type": "string"}
    elif plain in _MAYBE_NUMBER:
        spec = {"type": "integer"}
    elif re.match(r"\W*(?:the )?(?:(?:max|min)(?:imum|imal)? )?(?:number|count) of\b", about, re.IGNORECASE) \
            or re.search(r"\buse this number of\b|\bat most " + re.escape(value.strip("<>")) + r" [a-z]", about) and "size" not in plain:
        spec = {"type": "integer"}
    elif default is not None and re.fullmatch(r"[+-]?\d+(?:\.\d+)?", default) and plain not in {"string", "text", "str", "size", "duration", "time", "version", "date"} \
            and not (tag and tag.group(1) == "string"):
        spec = {"type": "number"}       # 5 may also be 5.5; the program knows
    else:
        spec = {"type": "string"}
    if spec["type"] in {"integer", "number"}:
        low, high = _range(about, spec["type"] == "number")
        if low is not None:
            spec["min"] = _number_text(low)
        if high is not None and (low is None or high > low):
            spec["max"] = _number_text(high)
        if spec.get("min", -1) < 0:
            spec["allow_leading_dash"] = True       # a negative number is no option
    if default is not None and default.lower() not in {"none", "null", "undefined", "", "[", "[]", "{}", "{", "unset", "empty"}:
        typed = _typed(spec["type"], default)
        if spec["type"] == "enum" and typed not in spec["enum"]:
            typed = next((item for item in spec["enum"] if item.lower() == default.lower()), typed)
        if typed is not None and (spec["type"] != "enum" or typed in spec["enum"]):
            spec["default"] = typed
    return spec


def _direction(names: str, value: str, about: str) -> str:
    """``in``, ``out``, ``outdir``, ``indir`` or an empty text for a value that is no file."""
    named, held = _words(names), _words(split_name(value))
    both = named | held
    if value_choices(value) or split_name(value).lower() in _INTEGER | _NUMBER | _MAYBE_NUMBER | {"text", "url", "uri", "regex", "pattern", "glob"}:
        return ""
    if both & {"string", "text", "str", "message", "code", "query", "expression", "regexp"} and not both & (_STRONG_FILE | _FOLDER_WORDS) \
            and (len(split_name(names).split()) > 1 or not held & {"string", "str", "text"}):
        return ""       # "<input string>" is a text
    held_last = _words((re.findall(r"[A-Za-z]+", split_name(value)) or [""])[-1])
    last = (re.findall(r"[a-z]+", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", names).lower()) or [""])[-1]
    if last in _NO_FILE_NAMES and not held_last & {"file", "infile", "outfile"} or _SEVERAL_TEXT.search(about) and "file" not in held:
        return ""
    folder = bool(both & _FOLDER_WORDS)
    file = bool(both & _FILE_WORDS)
    about_first = re.split(r"[.;(]\s", about)[0]
    speaks_of_file = bool(_FILE_TEXT.search(about_first) or _PATH_TEXT.search(about_first))
    speaks_of_folder = bool(_FOLDER_TEXT.search(about_first))
    writes = bool(_WRITES.search(about_first))
    is_output = bool(both & _OUTPUT_WORDS) or (writes and (file or folder))
    if is_output:
        other = _NOT_A_FILE.search(" ".join(sorted(named))) or (_NOT_A_FILE.search(about_first) and not (held & (_STRONG_FILE | {"path"}) or writes))
        if other and not (held & (_STRONG_FILE | _FOLDER_WORDS)):
            return ""
        if folder or (speaks_of_folder and not speaks_of_file and not held & _STRONG_FILE):
            return "outdir"
        if file or writes or speaks_of_file or held & _OUTPUT_WORDS or not about:
            return "out"
        return ""
    if folder and not file:
        return "indir"
    if (held | named) & {"archive", "zipfile", "tarball"} and not re.search(
        r"\b(?:reads?|extracts?|from|input|opens?|lists?|listing|tests?|shows?)\b", about_first, re.IGNORECASE,
    ):
        return ""       # it may be read or written; a name in the job folder fits both
    if held_last & (_STRONG_FILE | {"input", "path", "paths", "source", "src", "archive"}) or named & (_STRONG_FILE | {"input"}):
        if speaks_of_folder and not speaks_of_file:
            return "indir"
        if "string" in held and not speaks_of_file:
            return ""
        return "in"
    if both & {"image", "images"} and not about:
        return ""       # a picture, or a container
    if (file and (speaks_of_file or not about)) or (both & {"target", "targets", "script", "scripts"} and speaks_of_file):
        return "in"
    return "in" if speaks_of_file and re.match(r"\W*(?:path (?:to|of)|(?:the |an? |optional )*(?:\w+ )?(?:input )?(?:file|files|image|document|video|archive)(?:\(s\))? (?:to|with|containing|that|which|from|used)|(?:the |an? )?(?:input|source) (?:file|image|video|document)\b|read |load )", about_first, re.IGNORECASE) \
        and not _NOT_A_FILE.search(" ".join(sorted(named))) else ""


def value_direction(name: str, about: str) -> str:
    """The same rules for the param of a function."""
    return _direction(name, "", " ".join(about.split()))


def _file_ending(about: str, default: str | None, value: str) -> str:
    for text in (default or "", value, about):
        if match := re.search(r"\.([a-z][a-z0-9]{1,4})\b(?!\.|\w)", text):
            if match.group(1) not in {"com", "org", "net", "g", "e", "io"}:
                return "." + match.group(1)
    match = re.search(r"\b(json|csv|html|pdf|png|jpg|svg|xml|yaml|zip|mp3|mp4|wav|gif|tar)\b", about, re.IGNORECASE)
    return "." + match.group(1).lower() if match else ""


# ---------------------------------------------------------------- one command

class _Builder:
    def __init__(self, command_id: str, about: str, path: list[str], page: HelpPage, usage: HelpUsage) -> None:
        self.id, self.path, self.page, self.usage = command_id, path, page, usage
        self.about = about
        self.params: dict[str, dict[str, Any]] = {}
        self.inputs: dict[str, dict[str, Any]] = {}
        self.outputs: dict[str, Any] = {}
        self.argv: list[str] = list(path)
        self.left_out: list[str] = []
        self.reasons: list[str] = []
        self.output_words: list[str] = []

    def name(self, text: str) -> str:
        base = re.sub(r"_+", "_", re.sub(r"[^A-Za-z0-9]+", "_", text)).strip("_") or "value"
        if not base[0].isalpha():
            base = "option_" + base
        base = base[:56]
        if base.lower() in RESERVED:
            base += "_value"
        name, number = base, 2
        while name in self.params or name in self.inputs:
            name, number = f"{base}_{number}", number + 1
        return name

    # ---- options

    def skipped(self, option: HelpOption) -> str:
        """Why an option is not offered; an empty text when it is."""
        longest = option.name.lstrip("-")
        if _SKIP_OPTIONS.match(longest) or (not option.value and _SKIP_SWITCHES.match(longest)) or (not option.value and _HELP_TEXT.match(option.about)):
            return "quiet"
        if set(option.names) & {"-h", "-?"} and re.search(r"^$|\bhelp\b|\busage\b|\bprint \w+ options\b", option.about, re.IGNORECASE):
            return "quiet"
        if set(option.names) <= {"-V", "-v"} and re.search(r"\bversion\b", option.about, re.IGNORECASE) and "verbos" not in option.about.lower():
            return "quiet"
        if not re.match(r"-", option.names[0]) or re.search(r"[*?@#%]", option.names[0]):
            return "quiet"
        if option.value and re.search(r"\bpass ?(?:word|phrase)\b(?! (?:list|length|policy|file))", option.about[:60], re.IGNORECASE) or _SECRET.search(longest) and (option.value or not self.page.style) and not re.search(r"(?:^|-)no-", longest):
            return "named"
        if re.search(r"\bweb ?server\b", option.about, re.IGNORECASE) or _WATCHED.search(option.about) and not option.value or _ENDLESS_OPTION_TEXT.search(option.about) and not option.value:
            return "named"
        return ""

    def option(self, option: HelpOption, tagged: bool) -> None:
        why = self.skipped(option)
        flag = option.name
        if why:
            if why == "named":
                self.left_out.append(flag)
            if option.required:
                self.reasons.append(f"It needs {flag}, which cannot be given here.")
            return
        about = _short(option.about)
        tag = _TAG.search(option.about) if tagged else None
        value = option.value
        if not value and tag and tag.group(1) in {"string", "number", "array"}:
            value = tag.group(1)
        if not value and tagged and (_listed_choices(option.lines) or not tag) and not option.value_optional:
            value = "value"
        if not value and (option.joined or option.glued):
            value = "value"
        extra = {"description": about} if about else {}
        if not value:
            self.switch(option, flag, about, extra, bool(tag and tag.group(1) == "count"))
            return
        default = _default(option.about)
        if split_name(value).lower() in {"bool", "boolean"}:
            self.params[self.name(flag)] = {"type": "boolean", "flag": flag + "=", "optional": True, **extra}
            return
        if option.joined and not option.together and (flag.startswith("--") or len(option.names) == 1):
            words, joined = flag + "=", False
        elif option.glued and (option.value_optional or flag == "-" or not flag.startswith("--")):
            words, joined = flag, True
        else:
            words, joined = flag, False
        place: dict[str, Any] = {"flag": words, **({"joined": True} if joined else {})}
        repeat = option.repeat or _repeats(option.about) or split_name(value).lower() in _LIST or bool(tag and tag.group(1) == "array")
        if repeat:
            place["repeat"] = True
        if option.together:
            place["together"] = True
        if option.count > 1:
            place |= {"repeat": True, "together": True, "min_items": option.count, "max_items": option.count}
        way = _direction(flag, value, option.about) if option.count == 1 and flag != "-" else ""
        if way == "in" and len(self.inputs) < MAX_INPUTS:
            self.inputs[self.name(flag)] = _input_spec(option.about, value) | place | {"required": option.required} | extra
            return
        if way in {"out", "outdir"} and not repeat:
            main = option.required or _is_main_output(option) or _words(flag) & _OUTPUT_WORDS
            if main and self.take_output(option, flag, words, joined, way, default):
                return
            self.params[self.name(flag)] = {
                "type": "string", "pattern": FILE_NAME_PATTERN, **place, **({} if option.required else {"optional": True}),
                "description": _short(about + " A plain name; the file is among the results."),
            }
            return
        spec = _value_spec(value, option.about, option.lines)
        name = self.name(flag) if flag != "-" else self.name("level")
        self.params[name] = {**spec, **place, **({} if option.required else {"optional": True}), **extra}

    def switch(self, option: HelpOption, flag: str, about: str, extra: dict[str, str], counted: bool) -> None:
        if (counted or _COUNTED.search(option.about) or option.repeat) and not re.search(r"--no-", flag):
            self.params[self.name(flag)] = {"type": "integer", "min": 0, "max": 5, "switch": flag, "optional": True, **extra}
            return
        if _default(option.about) == "true" and self.page.style == "cobra":
            self.params[self.name(flag)] = {"type": "boolean", "flag": flag + "=", "default": True, "optional": True, **extra}
            return
        if re.match(r"\W*(?:write|output|print|send)s? (?:\w+ )?(?:on|to) (?:the )?(?:standard out(?:put)?|stdout)\b", option.about, re.IGNORECASE):
            # Without it such programs change the file in place, where no result would be found.
            self.params[self.name(flag)] = {"type": "boolean", "switch": flag, "default": True, **extra}
            return
        self.params[self.name(flag)] = {"type": "boolean", "switch": flag, "optional": True, **extra}
        if option.off:
            self.params[self.name(option.off)] = {"type": "boolean", "switch": option.off, "optional": True, "description": f"The opposite of {flag}."}

    def take_output(self, option: HelpOption | None, flag: str, words: str, joined: bool, way: str, default: str | None) -> bool:
        """The first real output of a command becomes ``{output}``; the others are plain names in the job folder."""
        if self.outputs:
            return False
        value = option.value if option else ""
        about = option.about if option else ""
        self.outputs = {"glob": "output/*", "kind": "folder"} if way == "outdir" else {"glob": "*", "kind": "file"}
        if flag:
            if joined or words.endswith("="):
                self.outputs["flag"] = words
                if joined and not words.endswith("="):
                    self.outputs["joined"] = True
                self.output_words = ["{output}"]
            else:
                self.output_words = [words, "{output}"]
        if way == "outdir":
            self.outputs["name"] = "output"
            return True
        self.outputs["name"] = "output" + (_file_ending(about, default, value) or _file_ending(self.about, None, "") or ".txt")
        self.outputs["name_from"] = "output_name"
        return True

    # ---- arguments

    def argument(self, argument: HelpArgument, arguments: list[HelpArgument]) -> None:
        place: dict[str, Any] = {}
        repeat = argument.repeat or bool(re.fullmatch(r"(?:\w+ )?(?:files|paths|targets|inputs|images|sources|filenames|files or directories)", argument.name, re.IGNORECASE))
        if repeat:
            place = {"repeat": True, "min_items": 1 if argument.required else 0}
        extra = {"description": _short(argument.about)} if argument.about else {}
        way = _direction(argument.name, "", argument.about) if not argument.choices else ""
        lower = argument.name.lower()
        if not way and not argument.choices and re.search(r"\w\.[a-z]\w{0,4}$", argument.name):
            way = "in"      # script.js
        last = argument is arguments[-1]
        if "_or_" in lower and re.search(r"(?:^|_)(?:number|url|id|sha|commit_sha|branch|tag|name)s?(?:_|$)", re.sub(r"\W", "_", lower)):
            way = ""        # not always a file
        if way in {"in", ""} and last and len(arguments) > 1 and not argument.choices:
            # "cp SOURCE... DEST" and "convert INPUT NAME": a last name after an input is the output.
            before = [_direction(item.name, "", item.about) for item in arguments[:-1]]
            if ({"in"} & set(before) and re.search(r"^(?:dest|target|to|new|out|directory)", lower)) or (
                re.fullmatch(r"(?:out)?(?:file ?name|file|path)", lower) and any(re.fullmatch(r"url|uri|link", item.name.lower()) for item in arguments[:-1])
            ):
                way = "outdir" if lower.startswith("dir") else "out"
        if way == "out" and re.match(r"dest|target|to\b", lower) and not any(_direction(item.name, "", item.about) == "in" for item in arguments[:-1]):
            way = ""        # "transfer NUMBER DESTINATION" is about no file
        if way == "indir" and last and len(arguments) > 1 and "in" in [_direction(item.name, "", item.about) for item in arguments[:-1]]:
            way = "outdir"
        if way == "in" and len(self.inputs) < MAX_INPUTS:
            name = self.name(lower)
            self.inputs[name] = _input_spec(argument.about, argument.name) | place | {"required": argument.required} | extra
            self.argv.append("{" + name + "}")
            return
        if way in {"out", "outdir"} and self.take_output(None, "", "", False, way, None):
            self.outputs["name"] = "output" if way == "outdir" else "output" + (
                _file_ending(argument.about, None, argument.name) or _file_ending(self.about, None, "") or ".txt")
            self.argv.append("{output}")
            return
        name = self.name(lower)
        if lower.startswith("choice"):
            name = self.name("choice")
        spec = {"type": "enum", "enum": argument.choices} if argument.choices else _value_spec(argument.name, argument.about, argument.lines)
        if way in {"out", "outdir"}:
            spec = {"type": "string", "pattern": FILE_NAME_PATTERN}
        spec.pop("allow_leading_dash", None)
        self.params[name] = {**spec, **place, **({} if argument.required else {"optional": True}), **extra}
        self.argv.append("{" + name + "}")

    # ---- all together

    def build(self) -> AppCommand:
        tagged = self.page.style == "yargs" and not any(option.about.lstrip().startswith("[") for option in self.page.options)
        options = _different(self.page.options)
        rest = [option for option in options if not _is_main_output(option)]
        for option in options:
            if _is_main_output(option) and len(self.params) < MAX_PARAMS:
                self.option(option, tagged)
        arguments = [argument for argument in self.usage.arguments if not _is_filler(argument)]
        if len(arguments) > MAX_ARGUMENTS:
            self.reasons.append("It has too many arguments.")
            arguments = arguments[:MAX_ARGUMENTS]
        options_last = self.options_last(options)
        for kind, name in self.usage.parts:
            if kind == "argument":
                for argument in arguments:
                    if argument.name == name:
                        self.argument(argument, arguments)
            elif kind == "word":
                self.argv.append(name)
            elif "{options}" not in self.argv and not options_last and (kind == "options" or self.page.style != "argparse"):
                self.argv.append("{options}")
        for option in rest:
            if len(self.params) >= MAX_PARAMS:
                self.left_out.append("further options")
                break
            self.option(option, tagged)
        self.order(options)
        if self.output_words:
            place = self.argv.index("{options}") + 1 if "{options}" in self.argv else len(self.argv)
            self.argv[place:place] = self.output_words
        self.finish()
        return self.command()

    def order(self, options: list[HelpOption]) -> None:
        """Keeps the order of the help text, which a person knows."""
        place = {name: number for number, option in enumerate(options) for name in (option.name, option.off)}

        def rank(item: tuple[str, dict[str, Any]]) -> int:
            return place.get(str(item[1].get("flag") or item[1].get("switch") or "").rstrip("="), -1)

        self.params = dict(sorted(self.params.items(), key=rank))

    def options_last(self, options: list[HelpOption]) -> bool:
        """A flag that takes all words after it must not take the arguments, so it stands behind them."""
        greedy = any(option.greedy or option.together for option in options)
        return bool(self.usage.arguments) and (greedy or self.page.style == "argparse" and any(option.value_optional for option in options))

    def finish(self) -> None:
        if not self.outputs and re.search(r"\boutput pieces\b|\b(?:in)?to (?:\w+ ){0,3}(?:files|pieces|chunks)\b", self.about, re.IGNORECASE):
            self.outputs = {"glob": "*", "kind": "file"}        # it chooses the names of its files itself
        elif not self.outputs:
            ending = ".json" if re.search(r"\b(?:as|in|to|print|prints|output) json\b", self.about, re.IGNORECASE) else ".txt"
            self.outputs = {"glob": "*", "kind": "printed", "name": "output" + ending}
        elif self.outputs.get("name_from"):
            self.params["output_name"] = {
                "type": "string", "pattern": r"[A-Za-z0-9][A-Za-z0-9._ -]{0,119}", "optional": True, "default": self.outputs["name"],
                "description": "Name of the result with its ending, for example result.png. The ending often chooses the format.",
            }
        if self.outputs["kind"] != "printed":
            for spec in self.params.values():
                if spec.get("switch") and spec.get("default") is True:      # the result goes to a file already
                    del spec["default"]
                    spec["optional"] = True
        text = self.page.text.lower()
        if not self.inputs and re.search(r"standard input|\bstdin\b", text) and len(self.inputs) < MAX_INPUTS:
            self.inputs["stdin_file"] = {
                "extensions": ["*"], "max_bytes": DEFAULT_INPUT_BYTES, "required": False, "stdin": True, "description": "Text or data that the program reads as standard input.",
            }

    def command(self, enabled: bool = True) -> AppCommand:
        about = self.about.rstrip()
        if self.left_out:
            about += (" " if about else "") + "Left out: " + ", ".join(self.left_out[:12]) + "."
        if self.reasons:
            enabled = False
            about = "Switched off: " + " ".join(dict.fromkeys(self.reasons)) + (" " + about if about else "")
        argv = self.argv
        if "{options}" == (argv[-1] if argv else "") or not any(spec.get("flag") or spec.get("switch") for spec in [*self.params.values(), *self.inputs.values()]):
            argv = [word for word in argv if word != "{options}"]
        return AppCommand(
            id=self.id, description=about[:1000], argv=argv, params=self.params, inputs=self.inputs,
            outputs=self.outputs, limits=dict(DEFAULT_LIMITS), enabled=enabled,
        )


def _is_main_output(option: HelpOption) -> bool:
    names = {name.lstrip("-").lower() for name in option.names}
    return bool(option.value or option.joined) and bool({"o", "output", "out", "outfile", "output-file", "outdir", "out-dir", "output-dir"} & names)


def _is_filler(argument: HelpArgument) -> bool:
    return argument.name.lower() in {"expression", "host-commands"} or not re.search(r"[A-Za-z]", argument.name)


def _different(options: list[HelpOption]) -> list[HelpOption]:
    """The same option can be described twice; the first description with text stays."""
    kept: list[HelpOption] = []
    seen: dict[str, HelpOption] = {}
    for option in options:
        if option.off in seen:
            option.off = ""
        names = [name for name in option.names if name not in seen]
        if not names:
            known = seen[option.names[0]]
            if known.about:
                if known.value and option.value and option.about and known.value != option.value and kept[-1] is known:
                    known.value = "VALUE"       # "--tabs=N" and "--tabs=LIST"
                continue
            known.value = known.value or option.value
            known.about = known.about or option.about
            continue
        option.names = names
        seen.update({name: option for name in (*names, option.off) if name})
        kept.append(option)
    return kept


def _input_spec(about: str, value: str) -> dict[str, Any]:
    endings = list(dict.fromkeys("." + item.lower() for item in re.findall(r"\*\.([A-Za-z0-9]{1,8})\b", f"{value} {about}")))
    return {"extensions": endings or ["*"], "max_bytes": DEFAULT_INPUT_BYTES}


def _short(text: str, limit: int = 240) -> str:
    text = re.sub(r"\s+", " ", re.sub(r"\[env: [^\[\]]*\]", "", text)).strip()
    return text if len(text) <= limit else text[:limit - 3].rsplit(" ", 1)[0] + "..."


def _identifier(words: list[str]) -> str:
    text = re.sub(r"_+", "_", re.sub(r"[^A-Za-z0-9]+", "_", "_".join(words))).strip("_") or "run"
    return (text if text[0].isalpha() else "run_" + text)[:64]


def _program_name(program: str) -> str:
    name = re.split(r"[/\\]", program.strip())[-1] or "program"
    return re.sub(r"\.(?:exe|py|js|mjs|cjs|sh|rb|pl|jar|php|dll)$", "", name)


def general_command(program: str, *, path: list[str] | None = None, about: str = "") -> AppCommand:
    """One command that takes any words. It is off until a person switches it on."""
    return AppCommand(
        id=_identifier(path or [_program_name(program), "words"]),
        description=("Switched off: the help text did not say clearly how this is used. Runs the program with the words that you give, one list item for each word. " + about).strip()[:1000],
        argv=[*(path or []), "{words}"],
        params={"words": {
            "type": "string", "repeat": True, "optional": True, "allow_leading_dash": True, "max_length": 4096,
            "description": "The words after the program, for example [\"--size\", \"10\"]. The name of an uploaded file is not known here.",
        }},
        inputs={"stdin_file": {"extensions": ["*"], "max_bytes": DEFAULT_INPUT_BYTES, "required": False, "stdin": True, "description": "Standard input."}},
        outputs={"glob": "*", "kind": "printed", "name": "output.txt"}, limits=dict(DEFAULT_LIMITS), enabled=False,
    )


def _why_off(name: str, about: str) -> str:
    word = name.lower()
    if word in _ENDLESS_COMMANDS or _ENDLESS_TEXT.search(about):
        return "It waits for a person or never ends."
    if word in _ACCOUNT_COMMANDS:
        return "It signs in to an account. Store passwords under Credentials."
    if word in _UPDATE_COMMANDS:
        return "It changes the installed program."
    if word in _REMOVE_COMMANDS:
        return "It removes things."
    return ""


class _Reader:
    """Asks for the help of subcommands, within limits."""

    def __init__(self, program: str, more: Callable[[list[str]], str] | None) -> None:
        self.program, self.more = _program_name(program), more
        self.calls = 0
        self.commands: list[AppCommand] = []
        self.ids: set[str] = set()
        self.texts: set[str] = set()
        self.waiting: list[tuple[str, str, list[str], str]] = []

    def ask(self, words: list[str]) -> str:
        if self.more is None or self.calls >= MAX_HELP_CALLS:
            return ""
        self.calls += 1
        try:
            return str(self.more(words) or "")
        except Exception:       # a subcommand without help is no reason to stop
            return ""

    def add(self, command: AppCommand) -> None:
        base, number = command.id, 2
        while command.id in self.ids:
            command = command.model_copy(update={"id": f"{base[:60]}_{number}"})
            number += 1
        try:
            check_command(command)
        except CommandInputError:
            command = general_command(self.program, path=command.argv[:1] if command.argv and command.argv[0].isidentifier() else None, about=command.description)
        self.ids.add(command.id)
        self.commands.append(command)

    def read(self, text: str, path: list[str], about: str = "", reason: str = "") -> None:
        page = read_help(text, [self.program, *path])
        self.texts.add(_fingerprint(text))
        usable = [usage for usage in page.usages if not usage.takes_command]
        names = {name: note for name, note in page.commands.items() if name.lower() not in _NEVER_COMMANDS and name not in path[-1:]}
        if page.style == "docopt":
            self.docopt(page, path)
            return
        if names and len(path) < MAX_DEPTH:
            self.waiting += [(name, note, path, reason) for name, note in names.items()]
        if names and not (usable and any(usage.arguments or usage.options for usage in usable)):
            return
        if not names and not usable and page.usages:
            usable = [HelpUsage(parts=[("options", "")])]
        self.one(page, usable, path, about or page.about, reason, bool(names))

    def subcommand(self, name: str, note: str, path: list[str], reason: str) -> None:
        inner = [*path, name]
        off = _why_off(name, note) or reason
        text = "" if off else self.ask([*inner, "--help"])
        if not off and len(text.strip()) < 20:
            text = self.ask(["help", *inner]) if len(path) == 0 else self.ask([*inner, "-h"])
        if len(text.strip()) >= 20 and _fingerprint(text) not in self.texts:
            self.read(text, inner, note, off)
            return
        why = off or "its own help text could not be read."
        command = general_command(self.program, path=inner, about=_short(note))
        self.add(command.model_copy(update={"id": _identifier(inner), "description": f"Switched off: {why} {_short(note)}".strip()}))

    def one(self, page: HelpPage, usable: list[HelpUsage], path: list[str], about: str, reason: str, has_commands: bool) -> None:
        if not usable and not page.options:
            if not has_commands:
                self.add(general_command(self.program, path=path or None, about=_short(about)))
            return
        usage = next((item for item in usable if item.arguments), usable[0] if usable else HelpUsage(parts=[("options", "")]))
        builder = _Builder(_identifier(path or [self.program]), _short(about, 600), path, page, usage)
        if usage.names_program:
            builder.reasons.append("It starts another program that the caller names.")
        if reason:
            builder.reasons.append(reason)
        elif not has_commands and (off := next((why for word in [*path[-1:], *usage.words] if (why := _why_off(word, about if path else ""))), "")):
            builder.reasons.append(off)
        names = {name.lstrip("-") for option in page.options for name in option.names}
        command = builder.build()
        if command.enabled and "port" in names and names & {"host", "bind", "listen", "address", "addr", "hostname"} and not any("{" + name + "}" in command.argv for name in command.inputs) \
                and command.outputs.get("kind") == "printed":
            command = command.model_copy(update={"enabled": False, "description": f"Switched off: it has a host and a port, so it may be a server that never ends. {command.description}"[:1000]})
        self.add(command)
        if not page.usages or page.style == "go":       # the text does not say which arguments there are
            self.add(general_command(self.program, path=path or None).model_copy(update={"id": _identifier([*(path or [self.program]), "words"])}))

    def docopt(self, page: HelpPage, path: list[str]) -> None:
        for usage in page.usages:
            if not usage.words and any(_SKIP_OPTIONS.match(option.names[0].lstrip("-")) for option in usage.options) and not usage.arguments:
                continue
            used = {name for kind, name in usage.parts if kind == "option"}
            needed = {item.names[0] for item in usage.options if item.required}
            own = HelpPage(about=page.about, style="docopt", text=page.text, usages=[usage], options=[
                HelpOption(list(option.names), option.value, option.value_optional, option.joined, about=option.about, lines=list(option.lines),
                           repeat=option.repeat, required=not needed.isdisjoint(option.names))
                for option in page.options if ("options", "") in usage.parts or used & set(option.names)
            ])
            about = " ".join([self.program, *usage.words]) + (f". {page.about}" if page.about else "")
            builder = _Builder(_identifier([*path, *usage.words] or [self.program]), _short(about, 600), path, own, usage)
            if off := next((reason for word in usage.words if (reason := _why_off(word, ""))), ""):
                builder.reasons.append(off)
            self.add(builder.build())


def _fingerprint(text: str) -> str:
    return re.sub(r"\s+", " ", clean_text(text)).strip()


def parse_commands(program: str, help_text: str, more: Callable[[list[str]], str] | None = None) -> list[AppCommand]:
    """All commands that the help text describes; at least one, which may be switched off."""
    reader = _Reader(program, more)
    if help_text.strip():
        reader.read(help_text, [])
    for name, note, path, reason in reader.waiting:       # grows while it runs, so near commands come before deep ones
        if len(reader.commands) >= 4 * MAX_COMMANDS:
            break
        reader.subcommand(name, note, path, reason)
    if not reader.commands:
        reader.add(general_command(program))
    commands = reader.commands
    if len(commands) > MAX_COMMANDS:        # those that are switched off go first
        commands = [command for command in commands if command.enabled][:MAX_COMMANDS] or commands[:MAX_COMMANDS]
    return commands


__all__ = ["DEFAULT_LIMITS", "FILE_NAME_PATTERN", "MAX_COMMANDS", "DEFAULT_INPUT_BYTES", "general_command", "parse_commands", "value_direction"]
