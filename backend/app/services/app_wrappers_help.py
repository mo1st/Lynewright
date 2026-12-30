# SPDX-License-Identifier: AGPL-3.0-or-later
"""Reads the help text of a command-line program. It only looks at the form of the text.

The common libraries print nearly the same picture: a usage line, and lists of options, arguments and
subcommands. ``read_help`` turns that picture into a ``HelpPage``. It never runs anything.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

# The patterns below look forwards from many places. They stay quick because no line and no explanation is longer than this.
MAX_HELP_CHARS, MAX_LINE_CHARS, MAX_ABOUT_CHARS = 200_000, 2_000, 6_000
MAX_USAGE_LINES, MAX_USAGE_TOKENS, MAX_OPTIONS = 400, 1_500, 3_000
MAX_NAME_CHARS, MAX_USAGE_ARGUMENTS = 60, 45
_COLOUR = re.compile(r"\x1b(?:\[[0-9;?]*[A-Za-z]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_BOX_EDGE = re.compile(r"^\s*[╭┌╰└├+][─-]{3}.*[╮┐╯┘┤+]\s*$")
_BOX_ROW = re.compile(r"^\s*[│┃|](.*)[│┃|]\s*$")
_USAGE = re.compile(r"^(?:\s*|.*[.)]\s+(?=usage:\s*$))(?:usage|synopsis)(?:\s+of\s+[^:\s]+)?\s*(?::|$|(?=\s+[\w./$-]+\s))\s*(.*)$", re.IGNORECASE)
_OPTION_NAME = re.compile(r"--?\[no-?\][A-Za-z0-9][\w.-]*|--?[A-Za-z0-9?#@][\w.+-]*")
_TITLE = re.compile(r"^(\s*)([A-Za-z](?:[\w ,'/()&.-]{0,77}[\w,'/()&.-])?)\s*(?:(:)\s*)?$")
_LONG_GAP = re.compile(r"(?<!\s)\s{100,}")
_ELLIPSIS = r"(?:\.\.\.|…|\.\.(?!\.))"
COMMAND_WORD = re.compile(r"^(?:sub-?)?commands?$", re.IGNORECASE)
_OPTIONS_WORD = re.compile(r"^-?(?:[\w-]+[ -])?(?:options?|flags?|opts|switches)$", re.IGNORECASE)
_NOT_CHOICES = {
    "file", "path", "url", "uri", "dir", "directory", "id", "name", "number", "string", "image", "command",
    "integer", "int", "value", "filename", "data", "host", "address", "user", "group", "-", "stdin", "stdout", "key", "text", "regex", "pattern", "n",
}


@dataclass
class HelpOption:
    names: list[str]
    value: str = ""             # what stands for the value; empty for a switch
    value_optional: bool = False
    joined: bool = False        # written as --name=VALUE
    glued: bool = False         # written as -nVALUE
    about: str = ""
    lines: list[str] = field(default_factory=list)
    required: bool = False
    repeat: bool = False
    together: bool = False      # one flag, then several values
    greedy: bool = False        # takes all words that follow
    count: int = 1              # values after one flag
    off: str = ""               # the name that switches it off, when the text lists it as well

    @property
    def name(self) -> str:
        """The first long name, or the longest one."""
        return next((name for name in self.names if name.startswith("--")), max(self.names, key=len))


@dataclass
class HelpArgument:
    name: str
    about: str = ""
    lines: list[str] = field(default_factory=list)
    required: bool = True
    repeat: bool = False
    choices: list[str] = field(default_factory=list)


@dataclass
class HelpUsage:
    """One pattern of use. ``parts`` keeps the order: ("options", ""), ("option", name), ("argument", name) or ("word", text)."""

    parts: list[tuple[str, str]] = field(default_factory=list)
    arguments: list[HelpArgument] = field(default_factory=list)
    options: list[HelpOption] = field(default_factory=list)
    words: list[str] = field(default_factory=list)      # fixed words of docopt, or subcommands of argparse
    names_program: bool = False     # COMMAND stands for another program, as in "xargs COMMAND"
    takes_command: bool = False
    exclusive: bool = False


@dataclass
class HelpPage:
    about: str = ""
    style: str = ""
    usages: list[HelpUsage] = field(default_factory=list)
    options: list[HelpOption] = field(default_factory=list)
    arguments: list[HelpArgument] = field(default_factory=list)
    commands: dict[str, str] = field(default_factory=dict)
    text: str = ""


def _box_title(line: str) -> str:
    """``Options`` from ``+-- Options --+``."""
    text = line.strip()
    inner = text[1:-1]
    if not inner or text[0] not in "╭┌+" or text[-1] not in "╮┐+" or inner[0] not in "─-" or inner[-1] not in "─-":
        return ""
    inner = inner.strip("─-")
    return inner.strip() if inner[:1].isspace() and inner[-1:].isspace() else ""


def clean_text(text: str) -> str:
    """Removes colours, boxes, overprinting, tabs, very long gaps and more than one empty line in a row."""
    text = re.sub(r".\x08", "", _COLOUR.sub("", text[:MAX_HELP_CHARS]))
    lines: list[str] = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ").replace("\u00a0", " ").split("\n"):
        line = _LONG_GAP.sub(" " * 99, line)[:MAX_LINE_CHARS]
        if title := _box_title(line):
            lines += ["", title.rstrip(":") + ":"]
        elif _BOX_EDGE.match(line):
            lines.append("")
        elif row := _BOX_ROW.match(line):
            inner = row.group(1).rstrip()
            lines.append(" " + re.sub(r"^(\s*)\*(?=\s+\S)", r"\1 ", inner) if inner.strip() else "")
        else:
            lines.append(line.rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines))


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def split_name(name: str) -> str:
    """The plain word inside ``<file>``, ``[file]`` or ``"file"``."""
    return name.strip().strip("<>[](){}\"'`=:").strip()


def value_choices(value: str) -> list[str]:
    """``{a,b}``, ``[a|b]`` or ``a|b`` as a list, or nothing when the words are only kinds of values."""
    inner = value.strip()
    if inner[:1] in "{[<(" and inner[-1:] in "}])>":
        inner = inner[1:-1]
    parts = [part.strip().strip("\"'") for part in re.split(r"[|,]" if value.strip()[:1] == "{" else r"\|", inner)]
    if len(parts) < 2 or any(not re.fullmatch(r"[\w.+:/@*-]{1,60}", part) or part.startswith("-") for part in parts):
        return []
    kinds = [part.lower() in _NOT_CHOICES for part in parts]
    if all(kinds) or (any(kinds) and value.strip()[:1] not in "{["):
        return []
    # Capital words in angle brackets or without brackets stand for values; in [A|B] and {A,B} they are choices.
    if value.strip()[:1] not in "{[" and all(part.isupper() and len(part) > 1 for part in parts):
        return []
    return list(dict.fromkeys(parts))


# ---------------------------------------------------------------- one line with an option

def _read_value(text: str) -> tuple[str, int]:
    """One word for a value at the start of ``text``, with balanced brackets."""
    depth, end = 0, 0
    for end, char in enumerate(text):
        if char in "<[{(":
            depth += 1
        elif char in ">]})":
            depth -= 1
            if depth < 0:
                return text[:end], end
        elif depth <= 0 and (
            char == " " or (char == "," and text[end + 1:end + 2] in {"", " ", "-"}) or (char == "|" and text[end + 1:end + 2] == "-")
        ):
            return text[:end], end
    return text, len(text)


def _looks_like_value(word: str, after_gap: bool = False) -> bool:
    if re.fullmatch(r"[<\[{(].*[>\]})](?:\.\.\.|…)?,?", word) or re.fullmatch(_ELLIPSIS, word):
        return True
    if re.fullmatch(r"\w+=\w+(?:\[.*\]|,\S*)?", word):
        return True
    if re.fullmatch(r"\+?[A-Z][A-Z0-9_./:=|#%,-]*(?:…[.…]*)?(?:\[[^\]]*\](?:(?:\.\.|…)[.…]*)?)*", word) and (len(word) > 1 or word in "NKMSFDPWHTX"):
        return True
    if word in {"or", "and", "with", "is", "to", "for", "the", "a", "in", "of"}:
        return False
    return not after_gap and bool(re.fullmatch(r"\+?[a-z][\w.,:=/|\[\]%-]*(?:\.\.\.|…)?|\[?[\w@/][\w/|\[\]@.-]*", word))


def read_option(line: str) -> tuple[HelpOption, int] | None:
    """Reads ``-o, --output FILE  text``. Also gives the column where the text starts, or -1."""
    start = _indent(line)
    if line[start:start + 5] in {"-., -", "-?, -"}:
        start += 4      # a sign as a second name
    rest = line[start:]
    if not rest.startswith("-") or not _OPTION_NAME.match(rest):
        return None
    option = HelpOption(names=[])
    position = 0
    if levels := re.match(r"-(\d)\s*(?:\.\.\.?|to|-|…)\s*-(\d)\s+(?=\S)|-(?:NUM|#|<\w+>|\{[\d,-]+\})\s+(?=\S)", rest):
        about = rest[levels.end():].strip()     # "-0 ... -9" is one number after a dash
        option = HelpOption(["-"], "NUM", glued=True, about=about, lines=[about])
        if levels.group(1):
            option.lines[0] += f" ({levels.group(1)}-{levels.group(2)})"
        return option, start + levels.end()
    slash = False
    while match := _OPTION_NAME.match(rest, position):
        name = match.group(0).rstrip(".:,")
        position = match.start() + len(name)
        if negative := re.fullmatch(r"(--?)\[(no-?)\](.+)", name):
            name = negative.group(1) + negative.group(3)
        opposite = option.names and name.startswith("--") and (
            slash and option.names[-1].startswith("--") or re.sub(r"^--no-?", "--", name) in option.names)
        if opposite:
            option.off = name       # "--shout / --quiet" or "--color, --no-color"
        elif name not in option.names:
            option.names.append(name)
        position = _values_after_name(option, rest, position)
        joint = re.match(r"\s*(?:,|\||/|\bor\b)\s*(?=-)|,?\s+(?=--?[A-Za-z\[])", rest[position:])
        if joint and _is_alias(option, rest, position + joint.end(), joint.group(0)):
            position += joint.end()
            slash = joint.group(0).strip() == "/"
            continue
        break
    # Rich draws names, value and text as columns; "--config -c, <file>" puts the value after the comma.
    column = re.match(r"(?:,\s*|\s{2,})([A-Z]+ RANGE|\S+)(?=\s{2,}|\s*$)", rest[position:])
    if not option.value and (column and _looks_like_value(column.group(1), after_gap=True) or column and column.group(1).endswith(" RANGE")) \
            and (rest[position + column.end():].strip() or rest[position] == ","):
        _set_value(option, column.group(1))
        position += column.end()
    tail = rest[position:]
    text = re.sub(r"^\s*(?:--?|:|=>|,)\s+", "", tail).strip()
    if tail and not tail[0].isspace() and tail[0] not in ":,;.":
        return None
    column_at = start + position + (len(tail) - len(tail.lstrip())) if text else -1
    if re.match(r"(?:and|or|when|is|are|options?|can|will)\b", text) and not re.match(r"\s{2,}|\t", tail):
        return None     # a sentence that begins with the name of an option
    option.about = text
    option.lines = [text] if text else []
    return option, column_at


def _is_alias(option: HelpOption, rest: str, position: int, joint: str) -> bool:
    match = _OPTION_NAME.match(rest, position)
    if not match:
        return False
    if joint.strip():
        return True
    if len(joint) == 1 and re.match(r"-\w,", rest[position:]):
        return True     # "--config -c, <file>"
    if re.fullmatch(r"-\w", match.group(0)) and all(name.startswith("--") for name in option.names):
        return True     # "--width   -w"
    # "-q    --quiet" names one option twice; "-f  text  -u  text" names two.
    if re.sub(r"^--no-?", "--", match.group(0)) in option.names:
        return True     # "--keep    --no-keep"
    return len(joint) >= 1 and match.group(0).startswith("--") and all(not name.startswith("--") for name in option.names)


def _set_value(option: HelpOption, value: str) -> None:
    value = value.rstrip(",")
    if value.startswith("-"):
        return
    if inner := re.fullmatch(r"<([^<>]*?)\s?" + _ELLIPSIS + r"\s?>", value):
        value, option.repeat, option.greedy = f"<{inner.group(1)}>", True, True
    if (kinds := re.fullmatch(r"<([A-Z]+(?: [A-Z]+)+)>(?:\.\.\.)?", value)) and " RANGE" not in value:
        option.count = len(kinds.group(1).split())      # click: <INTEGER INTEGER>...
        value = kinds.group(1).split()[0]
    if re.search(_ELLIPSIS + r"$", value):
        value = re.sub(_ELLIPSIS + r"$", "", value)
        option.repeat = option.repeat or "," not in value
        option.greedy = option.greedy or (value.startswith("<") and option.repeat)
    if value and not option.value:
        option.value = value


def _values_after_name(option: HelpOption, rest: str, position: int) -> int:
    tail = rest[position:]
    if match := re.match(r"\[=?", tail):
        value, length = _read_value(tail)
        if length > 2:
            option.value_optional = True
            option.joined = option.joined or tail.startswith("[=")
            option.glued = option.glued or not tail.startswith("[=")
            _set_value(option, re.sub(r"^\[=?|\]$", "", value))
        return position + length
    if tail.startswith("=") and len(tail) > 1 and tail[1] != " ":
        value, length = _read_value(tail[1:])
        option.joined = True
        _set_value(option, value)
        return position + 1 + length + _more_values(option, rest[position + 1 + length:])
    if re.match(_ELLIPSIS, tail):
        option.repeat = True
        return position + len(re.match(_ELLIPSIS, tail).group(0))
    if tail.startswith("<"):        # -O<level>
        value, length = _read_value(tail)
        option.glued = True
        _set_value(option, value)
        return position + length
    if not re.match(r" [^\s/|-]", tail):
        return position
    value, length = _read_value(tail[1:])
    if tail[1 + length:].startswith(" RANGE") and value.isupper():
        value, length = value + " RANGE", length + 6
    after = tail[1 + length:]
    # Without a wide gap the word is only a value when nothing speaks for running text.
    gap = re.match(r"\s*$|\s{2,}|,\s|\s*[|/]\s*-|\s+-|\s:\s", after)
    typical = value.endswith(" RANGE") or _looks_like_value(value) and (gap or value[:1] in "<[{" or value.isupper())
    several = re.match(r"(?:\s\S+){1,4}?(?=\s{2,}|\s*$)", after)
    if not typical and not (several and len(tail) > 60 and _looks_like_value(value)):
        words = (value + (several.group(0) if several else "")).split()
        if not several or len(words) > 3 or not all(_looks_like_value(word) for word in words) \
                or not after[several.end():].strip():
            return position
    if value.startswith("[") and not value.startswith("[="):
        option.value_optional = True
        if not value_choices(value):
            value = re.sub(r"^\[|\](?=$|\.)", "", value)
        else:
            option.value_optional = False
    _set_value(option, value)
    return position + 1 + length + _more_values(option, after)


def _more_values(option: HelpOption, after: str) -> int:
    """``W H`` after a flag means two values, ``X [X ...]`` one or more."""
    if match := re.match(r" (?:\[[^\]\s]+ " + _ELLIPSIS + r"\]|\[[^\]\s]*\s?" + _ELLIPSIS + r"\]|" + _ELLIPSIS + r")(?=[,\s]|$)", after):
        option.repeat = option.together = True
        return match.end()
    if option.count > 1:
        return len(re.match(r"(?: <[^>]+>| [A-Z]\w*)*", after).group(0))
    used = 0
    while match := re.match(r" (<[^>]+>|\[?[A-Za-z][\w:-]*\]?)(?=\s{2,}|\s*$|,|\s[<\[A-Z])", after[used:]):
        word = match.group(1)
        if not (word[0] in "<[" or word.isupper() or (option.value.islower() and re.fullmatch(r"\w+", option.value))):
            break
        used += match.end()
        option.count += 1
    return used


# ---------------------------------------------------------------- the usage lines

def _tokens(text: str) -> list[str]:
    # "[flags and input files in any order]" is a sentence in brackets.
    text = re.sub(r"\(see [^()]*\)", "", text.replace("(s)", "s"), flags=re.IGNORECASE)
    text = re.sub(r"\[([A-Za-z]+(?: [A-Za-z]+){3,})\]", lambda match: ("[options] " if re.search("option|flag", match[1]) else "")
                  + ("[file ...]" if "file" in match[1] else ""), text)
    return re.findall(
        r"<[^<>]*>(?:[=:/,.@](?:<[^<>]*>|\w+))*|" + _ELLIPSIS + r"|\{[^{}\s,|]*[,|][^{}\s]*\}|[\[\](){}|]|--?\[no-?\][\w.-]+"
        r"|(?:(?!\.\.|…)[^\s\[\](){}|<>])+|\S", text,
    )[:MAX_USAGE_TOKENS]


class _UsageReader:
    def __init__(self, tokens: list[str], known: dict[str, HelpOption], docopt: bool, fixed: set[str] | None = None, *, has_commands: bool = True) -> None:
        self.has_commands = has_commands
        self.tokens, self.known, self.docopt = tokens, known, docopt
        self.fixed = fixed      # names of values when bare words are fixed words; None when they are values
        self.position = self.depth = 0
        self.usage = HelpUsage()

    def read(self) -> HelpUsage:
        self._sequence(True, "")
        return self.usage

    def _peek(self, ahead: int = 0) -> str:
        place = self.position + ahead
        return self.tokens[place] if place < len(self.tokens) else ""

    def _sequence(self, required: bool, closing: str) -> list[object]:
        made: list[object] = []
        alternatives = 0
        while token := self._peek():
            if len(self.usage.arguments) > MAX_USAGE_ARGUMENTS:
                self.position = len(self.tokens)        # no real pattern is so long
                break
            self.position += 1
            if token == closing or token in "])}":
                break
            if token == "|":
                alternatives += 1
            elif token == "[" and re.fullmatch(_ELLIPSIS, self._peek()) and self._peek(1) == "]":
                self.position += 2
                for item in made[-1:]:
                    self._repeat(item)
            elif re.fullmatch(_ELLIPSIS, token):
                if self.position > 1 and self.tokens[self.position - 2] == "[" and self.depth < 24:     # [...files]
                    self.depth += 1
                    made = self._sequence(required, closing)
                    self.depth -= 1
                    for item in made:
                        self._repeat(item)
                    return made
                for item in made[-1:]:
                    self._repeat(item)
            elif token in "[({" and self.depth >= 24:
                continue        # no real pattern is so deep
            elif token in "[({":
                self.depth += 1
                inner = self._sequence(required and token != "[", {"[": "]", "(": ")", "{": "}"}[token])
                self.depth -= 1
                if re.fullmatch(_ELLIPSIS, self._peek()):
                    self.position += 1
                    for item in inner:
                        self._repeat(item)
                made += inner
            elif token.startswith("-") and token not in {"-", "--"} and not _OPTIONS_WORD.match(token):
                made.append(self._option(token, required, closing))
            elif token not in {"-", "--"}:
                made += self._word(token, required)
        if alternatives and len(made) > 1 and all(isinstance(item, str) for item in made):
            for word in made:       # docopt: (set|remove)
                self.usage.parts.remove(("word", str(word)))
                self.usage.words.remove(str(word))
            choice = HelpArgument(f"choice{len(self.usage.arguments) + 1}", required=required, choices=[str(item) for item in made])
            self.usage.arguments.append(choice)
            self.usage.parts.append(("argument", choice.name))
            return [choice]
        if closing and len(made) == alternatives + 1 > 1 and all(isinstance(item, HelpArgument) and not item.choices for item in made):
            return [self._one_of(made)]
        if alternatives and len(made) > 1:
            self.usage.exclusive = True
            for item in made:
                if hasattr(item, "required"):
                    item.required = False
        return made

    def _one_of(self, made: list[Any]) -> HelpArgument:
        """``{<number> | <url>}`` is one value that can be written in two ways."""
        first, others = made[0], made[1:]
        # Groups in groups would double the name each time.
        name = "_or_".join(item.name for item in made[:20])[:MAX_NAME_CHARS].rstrip("_")
        names, places = {item.name for item in others}, {id(item) for item in others}
        self.usage.parts = [(kind, name if text == first.name else text) for kind, text in self.usage.parts if text not in names]
        self.usage.arguments = [item for item in self.usage.arguments if id(item) not in places]
        first.name, first.repeat = name, any(item.repeat for item in made)
        return first

    @staticmethod
    def _repeat(item: object) -> None:
        if isinstance(item, (HelpArgument, HelpOption)):
            item.repeat = True

    def _option(self, token: str, required: bool, closing: str) -> HelpOption:
        name, _, value = token.partition("=")
        joined = "=" in token
        optional = False
        if negative := re.fullmatch(r"(--?)\[no-?\](.+)", name):
            name = "".join(negative.groups())
        known = self.known.get(name)
        if not value:
            following = self._peek()
            if joined and (following.startswith("<") or following in "{[" and following):
                value = self._group_text()
            elif following == "[" and (self._peek(1).startswith("=") or (known and known.value_optional)):
                value, optional = self._group_text().strip("[]=").strip(), True
                joined = True
            elif self._is_value(following) and (known is None or known.value or (closing and self._peek(1) == closing)):
                self.position += 1
                value = following
            elif (known is None and following == "[" and closing and self._peek(2) == "]" and self._peek(3) == closing) or \
                    (known and known.value and following in {"[", "{"}):
                value, optional = self._group_text(), known is None or following == "["
        if value and self._peek() == "[" and self._peek(1)[:1] in {",", ":"}:
            self._group_text()      # <rule>[,<rule>...]
        for _ in range((known.count if known else 1) - 1):
            if self._is_value(self._peek()):
                self.position += 1
        if known and known.repeat and known.together:
            while self._peek() == "[":
                self._group_text()
        option = HelpOption([name], value, optional, joined, required=required)
        self.usage.options.append(option)
        self.usage.parts.append(("option", name))
        return option

    def _is_value(self, token: str) -> bool:
        return bool(token) and token[0] not in "[](){}|-." or bool(re.match(r"\{[^{}]+\}$", token))

    def _group_text(self) -> str:
        depth, parts = 0, []
        while token := self._peek():
            self.position += 1
            depth += (token in {"[", "{", "("}) - (token in {"]", "}", ")"})
            parts.append(token)
            if depth <= 0:
                break
        return "".join(parts)

    def _word(self, token: str, required: bool) -> list[object]:
        several = re.match(r"<" + _ELLIPSIS, token)
        plain = split_name(re.sub(_ELLIPSIS, "", token))
        previous = self.tokens[self.position - 2] if self.position > 1 else ""
        words = [plain]
        while not token.startswith("<") and self._peek() and re.fullmatch(r"[A-Za-z][\w'-]*", self._peek()) and previous == "[" \
                and not _OPTIONS_WORD.match(plain):
            # "[infile options]" and "[files or directories]" are one thing with several words.
            ahead = self.position
            group: list[str] = []
            while ahead < len(self.tokens) and re.fullmatch(r"[A-Za-z][\w'-]*", self.tokens[ahead]):
                group.append(self.tokens[ahead])
                ahead += 1
            if ahead < len(self.tokens) and self.tokens[ahead] == "]" and (
                _OPTIONS_WORD.match(group[-1]) or {"or", "and"} & set(group)
            ):
                self.position = ahead
                words += group
                plain = " ".join(words)
            break
        if _OPTIONS_WORD.match(plain) or plain.lower() in {"global options", "host-options"}:
            if ("options", "") not in self.usage.parts:
                self.usage.parts.append(("options", ""))
            if self._peek() == "[" and token.startswith("-"):
                self._group_text()      # -opts[modifiers]
            return []
        if COMMAND_WORD.match(plain) and not self.usage.arguments and not self.has_commands:
            self.usage.names_program = True
        elif COMMAND_WORD.match(plain) and not self.usage.arguments:
            self.usage.takes_command = True
            return []
        if self.usage.takes_command and plain.lower() in {"arg", "args", "arguments", "parameters"}:
            return []
        if self._peek() == "[" and re.fullmatch(r"\.\w+", self._peek(1)) and self._peek(2) == "]":
            self.position += 3      # file[.zip]
        if not plain or not re.search(r"[A-Za-z]", plain):
            return []
        leading = not self.usage.arguments and not self.usage.options
        if re.fullmatch(r"[a-z][a-z0-9_-]*", token) and (self.docopt or self.fixed is not None and token not in self.fixed and (
            leading and required or "|" in (previous, self._peek())
        )):
            self.usage.words.append(token)
            self.usage.parts.append(("word", token))
            return [token]
        choices = value_choices(token)
        name = plain if choices or "|" not in plain else plain.split("|")[0]
        if choices:
            name = ""
        if token.startswith("{") and re.fullmatch(_ELLIPSIS, self._peek()):
            self.usage.takes_command = True     # argparse writes subcommands as {a,b} ...
            self.usage.words = choices
            self.position += 1
            return []
        for known in self.usage.arguments:
            if name and known.name == name:     # "FILE [FILE ...]"
                known.repeat = True
                return [known]
        argument = HelpArgument(name or f"choice{len(self.usage.arguments) + 1}", required=required, repeat=bool(several), choices=choices)
        self.usage.arguments.append(argument)
        self.usage.parts.append(("argument", argument.name))
        return [argument]


def _drop_program(tokens: list[str], path: list[str]) -> list[str]:
    """Removes ``$``, the program and the subcommands, also ``python -m tool`` and ``npx tool``."""
    tokens = [token for token in tokens[:1] if token not in {"$", "%", ">", "#"}] + tokens[1:]
    base = [re.split(r"[/\\]", token)[-1].removesuffix(".exe").lower() for token in tokens[:16]]
    if len(tokens) > 2 and re.match(r"(?:python|py|pypy)[\d.]*$", base[0]) and tokens[1] == "-m":
        done = 3
    elif len(tokens) > 2 and base[0] == "java" and tokens[1] in {"-jar", "-cp"}:
        done = 3
    elif len(tokens) > 1 and re.match(r"(?:python|node|ruby|perl|php|deno|bun|npx|bunx|uvx|pipx|sudo)[\d.]*$", base[0]) and (
        base[1] == path[0].lower() or re.search(r"[/\\]|\.(?:py|js|mjs|rb|pl|php)$", tokens[1])
    ):
        done = 2
    else:
        done = 1
    # Words like "git remote add" after the program: only those that are really asked for.
    for name in path[1:]:
        for place in range(done, min(len(tokens), done + 12)):
            if name in tokens[place].split("|"):
                done = place + 1
                break
        else:       # called by a short name: the pattern shows the long one, "gh pr checkout" for "gh co"
            while done < len(tokens) and re.fullmatch(r"[a-z][a-z-]+", tokens[done]):
                done += 1
    return tokens[done:]


def _usage_lines(lines: list[str]) -> tuple[list[str], set[int]]:
    """The usage patterns, each as one line, and the numbers of the lines that they took."""
    patterns: list[str] = []
    used: set[int] = set()
    for number, line in enumerate(lines):
        match = _USAGE.match(line)
        if not match or number in used or (patterns and _indent(line) > 8):
            continue
        used.add(number)
        if re.match(r"\s*usage of \S+:\s*$", line, re.IGNORECASE):
            continue        # Go: the options follow at once
        first = match.group(1).strip()
        column = _indent(line)
        block: list[tuple[int, str]] = [(match.start(1), first)] if first else []
        following = number + 1
        while following < min(len(lines), number + MAX_USAGE_LINES):
            text = lines[following]
            written_closed = sum(item.count("[") - item.count("]") for _, item in block) == 0
            if not text.strip():
                if block:
                    break
                used.add(following)
                following += 1
                continue
            wrapped = block and _indent(text) == column == 0 and text[0] in "[<" and len(lines[following - 1]) > 50     # cut by a narrow window
            if _indent(text) <= column and not wrapped and not re.match(r"\s*or:", text) and not (not block and _indent(text) == column and following == number + 1):
                break
            if block and written_closed and (re.match(r"\s*[A-Z][a-z]+ [a-z]", text) or len(re.findall(r"(?:^|\s)[a-z']+(?=[\s,;.]|$)", text)) > 4):
                break       # a sentence
            written = " ".join(item for _, item in block)
            if block and text.lstrip().startswith("-") and written.count("[") <= written.count("]") and read_option(text):
                break
            block.append((_indent(text), text.strip()))
            used.add(following)
            following += 1
        program = ""
        for _, text in block:
            text = re.sub(r"^or:?(?:\s+|$)", "", text)
            if not text:
                continue
            if program and re.search(r"\s\|\s*" + re.escape(program) + r"\s", text):
                text = re.split(r"\s\|\s*(?=" + re.escape(program) + r"\s)", text)[-1]       # "command | tool FILE"
            text = re.sub(r"\s{2,}[a-z][a-z']*(?:\s[\w<>'.,-]+){2,}$", "", text)    # an explanation after the pattern
            word = text.lstrip("$ ").split(" ")[0]
            if not program or word == program or word.startswith(program + "."):
                program = program or word
                patterns += re.split(r"\s+or\s+(?=" + re.escape(program) + r"\s)", text)
            elif patterns:
                patterns[-1] += " " + text
        if len(patterns) > 24:
            break
    return patterns[:24], used


# ---------------------------------------------------------------- the lists

_ROW = re.compile(
    r"^\s*(?P<name>[A-Za-z0-9][\w.:+-]*?)(?P<aliases>(?:\s*[,|]\s*[A-Za-z][\w-]*)*)\*?"
    r"(?P<rest>(?:\s(?:\[[^\]]*\]|<[^>]*>|\{[^}]*\}|\.{3}|[A-Z][A-Z_|.]+))*)\s*:?(?:\s{2,}(?P<about>\S.*)|\s:\s*(?P<about2>.*)|:\s+(?P<about3>.*)|\s*)$"
)
_ARGUMENT_ROW = re.compile(
    r"^\s*(?P<name><[^>]+>|\[[^\]]+\]|\{[^}]+\}|[A-Za-z][\w./|-]*+)(?P<more>\s?(?:\[[^\]]*\]|" + _ELLIPSIS + r"))*:?(?:\s{2,}(?P<about>\S.*)|\s+-+\s(?P<about2>.*)|\s*)$"
)


def _section_kind(title: str) -> str:
    title = title.lower().strip(" :")
    if re.search(r"\b(?:example|environment|exit (?:status|code)|see also|learn more|alias(?:es)?$|topics?|author|bugs?|notes?$|copyright|^files$)", title):
        return "other"
    if re.search(r"\b(?:sub-?)?commands\b|\bsubcommands?\b", title) and not re.search(r"options|flags", title):
        return "commands"
    if re.search(r"\b(?:options?|flags|switches)\b", title):
        return "options"
    if re.search(r"^(?:positional(?:s| arguments| parameters)?|arguments?|args|parameters?|operands?)$", title):
        return "arguments"
    return ""


def read_help(text: str, path: list[str]) -> HelpPage:
    """Reads one help text. ``path`` is the program and its subcommands, as they were called."""
    page = HelpPage(text=clean_text(text))
    lines = page.text.split("\n")
    patterns, used = _usage_lines(lines)
    lines = _wider(lines)
    _read_lists(page, lines, used, path)
    known = {name: option for option in page.options for name in option.names}
    docopt = _is_docopt(patterns, page, path)
    # Where values are written <so> or as in "[flags]", a bare word at the start is a fixed word.
    marked = any(re.search(r"<\w[^<>]*>|\[flags\]", item) for item in patterns)
    fixed = {argument.name for argument in page.arguments} if marked and not docopt else None
    for pattern in patterns:
        tokens = _drop_program(_tokens(pattern), path)
        page.usages.append(_UsageReader(tokens, known, docopt, fixed).read())
    page.style = "docopt" if docopt else _style(page, patterns)
    if page.style == "go":
        page.usages = [HelpUsage(parts=[("options", "")])]
    for usage in page.usages:
        if usage.takes_command and usage.words and not docopt:
            for word in usage.words:
                page.commands.setdefault(word, "")
    if re.search(r"^NAME\s*$", page.text, re.MULTILINE):      # a manual page: its lists hold much more than commands
        named = {word for pattern in patterns for word in re.findall(r"[a-z][\w-]*", pattern)}
        page.commands = {name: note for name, note in page.commands.items() if name in named}
    else:
        _loose_commands(page, lines, used)
    if not page.commands and any(usage.takes_command for usage in page.usages) and page.style != "docopt":
        page.usages = [_UsageReader(_drop_program(_tokens(item), path), known, docopt, fixed, has_commands=False).read() for item in patterns]
    _merge(page)
    page.about = page.about or _about(lines, used)
    return page


def _wider(lines: list[str]) -> list[str]:
    """Where a long name leaves only one space before the explanation, its column in the other lines shows the border."""
    columns = [found[1] for line in lines if (found := read_option(line)) and found[1] > 0]
    counts = Counter(columns)
    column = max(set(columns), key=lambda item: counts[item]) if columns else 0
    if counts[column] < 5:
        return lines
    return [
        line[:column] + " " + line[column:] if re.match(r"\s*-", line) and line[column - 2:column - 1].strip() and line[column - 1:column] == " "
        and line[column:column + 1].strip() and (found := read_option(line)) and 0 < found[1] < column and not re.search(r"\s{2,}\S", line[_indent(line) + 5:column]) else line
        for line in lines
    ]


def _is_docopt(patterns: list[str], page: HelpPage, path: list[str]) -> bool:
    if len(patterns) < 2 or page.commands or any(re.search(r"\[(?:-?options?|flags|OPTIONS?)\]\s", item + " ") for item in patterns[:1]):
        return False
    first = [_drop_program(_tokens(item), path)[:1] for item in patterns]
    named = sum(bool(item and re.fullmatch(r"[a-z][a-z0-9_-]*|\(", item[0])) for item in first)
    return named * 2 > len(patterns) and any("<" in item or re.search(r"\b[A-Z]{2,}\b", item) for item in patterns) \
        and not re.search(r"\bor:", page.text)


def _style(page: HelpPage, patterns: list[str]) -> str:
    text = page.text
    if re.search(r"^\s*usage of [^\n]+:\s*$", text, re.IGNORECASE | re.MULTILINE):
        return "go"
    if "show this help message and exit" in text or re.search(r"^positional arguments:", text, re.MULTILINE):
        return "argparse"
    if re.search(r"\[(?:boolean|string|number|array|count)\]", text):
        return "yargs"
    if re.search(r"^(?:Available Commands|Global Flags|Flags):", text, re.MULTILINE):
        return "cobra"
    return ""


def _read_lists(page: HelpPage, lines: list[str], used: set[int], path: list[str]) -> None:
    section = ""
    item: HelpOption | HelpArgument | None = None
    command = ""
    indent, column = 0, -1
    blank = False
    for number, line in enumerate(lines):
        if number in used:
            item, command, section = None, "", ""
            continue
        if not line.strip():
            blank = True
            continue
        here = _indent(line)
        after_blank, blank = blank, False
        found = read_option(line) if section != "other" else None
        if found and item is not None and isinstance(item, HelpOption) and here > indent and (
            (column > 0 and here >= column) or (column < 0 and here > indent + 5)
        ):
            found = None        # running text that starts with a dash
        if found:
            option, column = found
            indent = here
            command = ""
            for part in _two_in_a_row(option, column):
                page.options.append(part)
                item = part
            continue
        if (item is not None or command) and here > indent and not (after_blank and column > 0 and here < column - 2):
            if command:
                if not page.commands[command]:
                    page.commands[command] = line.strip()
                continue
            assert item is not None
            if column < 0:
                column = here
            item.lines.append(line.strip())
            if isinstance(item, HelpArgument) and item.choices and (row := _ROW.match(line)) and row.group("name") in item.choices:
                page.commands[row.group("name")] = (row.group("about") or "").strip()
            continue
        title = _TITLE.match(line)
        if title and (title.group(3) or title.group(2).isupper() or _section_kind(title.group(2))) and not (
            section == "commands" and here > 0 and not title.group(3)
        ):
            kind = _section_kind(title.group(2))
            section = kind if kind or here == 0 else section
            item, command = None, ""
            continue
        if here == 0 and section in {"commands", "arguments"} and not _ROW.match(line):
            item, command, section = None, "", ""
            continue
        if section == "commands":
            command, indent = _command_row(page, line, path), here
            item = None
        elif section == "arguments" or (page.options and line.lstrip().startswith("<") and section != "other"):
            row = _ARGUMENT_ROW.match(line)
            item, command = None, ""
            if row:
                about = (row.group("about") or row.group("about2") or "").strip()
                name = row.group("name")
                item = HelpArgument(
                    split_name(re.sub(_ELLIPSIS, "", name)), about, [about] if about else [],
                    required=not name.startswith("["), repeat=bool(re.search(_ELLIPSIS, line[:row.end("name") + 6])),
                    choices=value_choices(name),
                )
                page.arguments.append(item)
                indent, column = here, (row.start("about") if about and row.group("about") else -1)
        else:
            item, command = None, ""
    page.options = page.options[:MAX_OPTIONS]
    for entry in [*page.options, *page.arguments]:
        entry.lines = [" ".join(line.split()) for line in entry.lines]
        while len(entry.lines) > 1 and sum(map(len, entry.lines)) > MAX_ABOUT_CHARS:
            entry.lines = entry.lines[:len(entry.lines) // 2]
        entry.about = " ".join(part for part in entry.lines if part)[:MAX_ABOUT_CHARS]
    for option in page.options:
        option.required = option.required or bool(re.search(r"[\[(](?:[^\])\[(]*[;,]\s*)?required[\])]", option.about, re.IGNORECASE))


def _two_in_a_row(option: HelpOption, column: int) -> list[HelpOption]:
    """``-f  text   -u  text`` describes two options in one line."""
    split = re.search(r"\s{2,}(?=-[A-Za-z0-9@]{1,2}\s{2,}\S)", option.about)
    if not split or column < 0:
        return [option]
    second = read_option(option.about[split.end():])
    option.about = option.about[:split.start()]
    option.lines = [option.about]
    return [option, second[0]] if second else [option]


def _command_row(page: HelpPage, line: str, path: list[str]) -> str:
    if re.fullmatch(r"\s*(?:[a-z][\w-]*,\s*){2,}(?:[a-z][\w-]*,?)?\s*|\s+[a-z][\w-]*,\s*[a-z][\w-]*\s*", line) or (
        page.style == "list" and re.fullmatch(r"\s+(?:[a-z][\w-]*(?:,\s*|\s+|$))+", line)
    ):
        page.style = "list"     # npm: names with commas
        for name in re.findall(r"[a-z][\w-]*", line):
            page.commands.setdefault(name, "")
        return ""
    words = line.split()
    while words and (words[0] in {"$", "npx"} or re.split(r"[/\\]", words[0])[-1].removesuffix(".exe") == path[0]):
        words = words[1:]
        line = "  " + line.strip().split(" ", 1)[1] if " " in line.strip() else ""
    if re.match(r"\s*[\[<]", line):       # the command that runs without a name
        page.about = page.about or re.sub(r"^(?:\s*(?:\[[^\]]*\]|<[^>]*>))+", "", line).strip()
        return ""
    row = _ROW.match(line)
    if not row or (page.style == "list" and row.group("name") in {"or", "and"}):
        return ""
    name = row.group("name").rstrip(":")
    if name.endswith(".") or name[:1].isdigit():
        return ""       # the end of a sentence, or a numbered list
    page.commands.setdefault(name, (row.group("about") or row.group("about2") or row.group("about3") or "").strip())
    return name


def _loose_commands(page: HelpPage, lines: list[str], used: set[int]) -> None:
    """Git lists its commands under headings that do not say so; the usage line does."""
    if page.commands or not any(usage.takes_command for usage in page.usages) or page.style == "docopt":
        return
    for number, line in enumerate(lines):
        if number in used or not line.startswith(" "):
            continue
        row = re.match(r"^\s{2,}([a-z][\w-]*)\s{2,}([A-Z].*)$", line)
        if row:
            page.commands.setdefault(row.group(1), row.group(2).strip())


def _merge(page: HelpPage) -> None:
    """Brings together what the usage line and the lists say."""
    by_name = {name: option for option in page.options for name in (*option.names, option.off) if name}
    patterns = [usage for usage in page.usages if usage.parts or usage.arguments]
    for usage in page.usages:
        for option in usage.options:
            known = by_name.get(option.names[0])
            if known is None:
                name = option.names[0]
                if re.fullmatch(r"-[A-Za-z0-9@%,#]{2,}", name) and not option.value and (
                    all("-" + letter in by_name for letter in name[1:]) or (len(name) > 3 and (not page.options or len(set(name[1:])) > 8))
                ):
                    # "[-abc]" stands for three switches.
                    for letter in name[1:]:
                        if letter.isalnum() and "-" + letter not in by_name:
                            by_name["-" + letter] = HelpOption(["-" + letter])
                            page.options.append(by_name["-" + letter])
                    continue
                known = HelpOption([name], option.value, option.value_optional, option.joined, repeat=option.repeat)
                by_name[name] = known
                page.options.append(known)
            elif option.value and not known.value:
                known.value, known.value_optional = option.value, option.value_optional
                known.joined = known.joined or option.joined
            known.repeat = known.repeat or option.repeat
    needed = [{item.names[0] for item in usage.options if item.required} for usage in patterns]
    for option in by_name.values():
        if patterns and all(not names.isdisjoint(option.names) for names in needed):
            option.required = True
    listed = {_plain(argument.name): argument for argument in page.arguments}
    for usage in page.usages:
        used = {_plain(item.name) for item in usage.arguments}
        for place, argument in enumerate(usage.arguments):
            known = listed.get(_plain(argument.name))
            if known is None and len(page.arguments) == len(usage.arguments):
                known = page.arguments[place]
                if argument.choices or argument.name.startswith("choice"):
                    pass
                elif _plain(known.name) in used:
                    known = None
            if known:
                argument.about, argument.lines = known.about, known.lines
                argument.choices = argument.choices or known.choices
                argument.repeat = argument.repeat or known.repeat
                if argument.name.startswith("choice") and not known.choices:
                    usage.parts = [(kind, known.name if name == argument.name else name) for kind, name in usage.parts]
                    argument.name = known.name
    if not any(usage.arguments for usage in page.usages) and page.arguments and not page.commands:
        usage = page.usages[0] if page.usages else HelpUsage(parts=[("options", "")])
        if not page.usages:
            page.usages.append(usage)
        for argument in page.arguments:
            usage.arguments.append(argument)
            usage.parts.append(("argument", argument.name))


def _plain(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _about(lines: list[str], used: set[int]) -> str:
    """The first sentence that is neither usage nor a list."""
    if match := re.search(r"^NAME\n\s+\S+(?:, \S+)* +(?:-|--|—|–) +(\S.*)$", "\n".join(lines), re.MULTILINE):
        return match.group(1)[:400]     # a manual page
    for number, line in enumerate(lines[:80]):
        text = line.strip()
        title = _TITLE.match(line)
        if read_option(line) or (title and title.group(3) and _section_kind(title.group(2)) in {"options", "arguments", "commands"}):
            break
        if number in used or not text or _USAGE.match(line):
            continue
        if re.fullmatch(r"(?:description|name|overview):?", text, re.IGNORECASE):
            continue
        if text.endswith(":") or text.isupper() or text[0] in "$#%<[(-=" or len(text.split()) < 3 or re.search(r"copyright|\(c\)|https?://|@\w+\.", text, re.IGNORECASE):
            continue
        if re.match(r"\S+ version \d|built with|configuration:|lib\w+ +\d", text):
            continue
        rest = [text]
        for more in lines[number + 1:number + 4]:
            if not more.strip() or read_option(more) or _USAGE.match(more) or re.search(r"[.:!]$", rest[-1]):
                break
            rest.append(more.strip())
        return " ".join(rest)[:400]
    return ""


__all__ = ["HelpArgument", "HelpOption", "HelpPage", "HelpUsage", "clean_text", "read_help", "read_option", "split_name", "value_choices"]
