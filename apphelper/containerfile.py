# SPDX-License-Identifier: AGPL-3.0-or-later
"""Checks the container file of a project and writes it anew. The build tool only ever sees what is written here.

Most of a container file runs inside the closed build. A few things are done by the build tool itself, outside
of it: pulling images, ``ADD`` with an address, and options such as ``RUN --network=host``. A search for bad
words is not enough, because the tool may read a line in another way than the search. So everything that is not
known is refused, and each instruction is written out as one plain line: its word in capitals, the options that
are allowed, and the rest. Images get their full name, so a short name can never mean another image on this
computer.
"""
from __future__ import annotations

import json
import re

INSTRUCTIONS = ("FROM", "ARG", "RUN", "COPY", "ADD", "ENV", "WORKDIR", "USER", "EXPOSE", "LABEL", "CMD", "ENTRYPOINT", "VOLUME", "STOPSIGNAL",
                "SHELL", "HEALTHCHECK", "MAINTAINER")
_VARIABLE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)(?::?-([^}]*))?\}|([A-Za-z_][A-Za-z0-9_]*))")
_IMAGE = re.compile(r"[a-z0-9][a-z0-9._-]*(?::[0-9]+)?(?:/[a-z0-9][a-z0-9._-]*)*(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(?:@sha256:[a-f0-9]{64})?")
_CONTINUED = re.compile(r"\\[ \t]*$")
_INNER = re.compile(r"[ \t]*(?:FROM|RUN|COPY|ADD|ONBUILD)[ \t]+--", re.IGNORECASE)
_STAGE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]*")
_PLATFORM = re.compile(r"--platform=[A-Za-z0-9/._${}:-]+")
_COPY_OPTIONS = {"--chown": re.compile(r"[A-Za-z0-9_.-]+(?::[A-Za-z0-9_.-]+)?"), "--chmod": re.compile(r"[A-Za-z0-9+=,-]+")}
_HEALTH_OPTION = re.compile(r"--(?:interval|timeout|start-period|start-interval|retries)=[0-9a-z.]+")
# Mounts that a build also works without. They are left out, so no mount ever reaches the build tool.
_MOUNT_KEYS = {"cache": {"type", "id", "target", "dst", "destination", "sharing", "mode", "uid", "gid", "ro", "readonly", "rw", "readwrite"},
               "tmpfs": {"type", "target", "dst", "destination", "size"}}
_MOUNT_WORDS = {"ro", "readonly", "rw", "readwrite"}  # Keys that may stand alone.
_MOUNT_VALUE = re.compile(r"[A-Za-z0-9_./:@+-]+")
_ADDED = re.compile(r"[A-Za-z0-9_.@%+=~,/*?\[\]-]+")
# More than any real container file needs, and little enough that reading one costs nothing.
MAX_INSTRUCTION, MAX_VALUE, MAX_ARGS, MAX_OPTIONS = 65_536, 4096, 100, 50
_BLOCK_WORD = re.compile(r"[\"']*\d*[\"']*")
_SHIFT = re.compile(r"[ \t]*[0-9$(]")
_ARCHIVE = re.compile(r"\.(?:tar(?:\..*)?|t[abgxl]z|tbz2?|tz2|tzst|gz|bz2|xz|zst|lzma|z)$", re.IGNORECASE)


class NotAllowed(ValueError):
    """A sentence that says which line is not possible and what to do instead."""


def full_name(image: str, registries: tuple[str, ...]) -> str:
    """The full name of an image from an admitted registry."""
    if not _IMAGE.fullmatch(image):
        raise NotAllowed(f"{image[:120]} is not a usable image name.")
    first, _, rest = image.partition("/")
    if not rest or not ("." in first or ":" in first or first == "localhost"):
        image = "docker.io/" + (image if rest else "library/" + image)
    host = image.split("/", 1)[0]
    if host not in registries:
        raise NotAllowed(f"Images from {host} are not allowed. Allowed are {', '.join(registries)}. "
                         "An administrator can change this with LYNEWRIGHT_APP_REGISTRIES.")
    return image


# --- reading

def _plain(line: str) -> None:
    """Letters of every language are fine. Signs that a person cannot see are not, because a tool may take them for a space or an end."""
    for char in line:
        if not (char == "\t" or char.isprintable()):
            raise NotAllowed(f"The container file has an invisible sign (U+{ord(char):04X}) in this line: {ascii(line.strip())[1:100]}. "
                             "Use only normal spaces, tabs and letters.")


def _lines(text: str) -> list[str]:
    """Each instruction as one line, without comments, joined as the build tool joins it: nothing is put between two parts."""
    result: list[str] = []
    parts: list[str] = []
    size, open_line = 0, False
    for line in text.removeprefix("\ufeff").replace("\r\n", "\n").split("\n"):
        bare = line.strip(" \t")
        if bare.startswith("#"):
            if not result and not open_line and re.match(r"#\s*escape\s*=(?!\s*\\\s*$)", bare, re.IGNORECASE):
                raise NotAllowed("The container file uses another escape sign. Only the usual \\ is supported.")
            continue  # Also between the parts of one instruction.
        if not bare:
            continue
        _plain(line)
        if open_line and _INNER.match(line):
            raise NotAllowed(f"This line looks like an instruction of its own, but the \\ before it makes it a part of another one: {bare[:120]}")
        open_line = bool(_CONTINUED.search(line))
        if open_line:
            line = _CONTINUED.sub("", line)
            if line.endswith("\\"):
                raise NotAllowed(f"A line with several \\ at its end can be read in two ways: {line.strip()[:120]}")
        parts.append(line)
        size += len(line)
        if size > MAX_INSTRUCTION:
            raise NotAllowed(f"One instruction of the container file is longer than {MAX_INSTRUCTION} characters. Put it into a script file of the project: {parts[0].strip()[:80]}")
        if not open_line:
            result.append("".join(parts))
            parts, size = [], 0
    result.append("".join(parts))
    found = [line.strip(" \t") for line in result if line.strip(" \t")]
    if any(_CONTINUED.search(line) for line in found):
        raise NotAllowed("The container file has a \\ that joins nothing.")
    return found


def _spaces(text: str) -> str:
    """Tabs between words become spaces. Inside quotes they stay, because there they belong to the text."""
    result, quote, skip = [], "", False
    for char in text:
        if skip:
            skip = False
        elif char == "\\" and quote != "'":
            skip = True
        elif char == quote:
            quote = ""
        elif not quote and char in "\"'":
            quote = char
        elif char == "\t" and not quote:
            char = " "
        result.append(char)
    return "".join(result)


def _options(rest: str) -> tuple[list[str], str]:
    """The words with -- at the beginning, and what follows them."""
    found = []
    while rest.startswith("--"):
        word, *more = re.split(r"[ \t]+", rest, maxsplit=1)
        found.append(word)
        if len(found) > MAX_OPTIONS:
            raise NotAllowed(f"One instruction has more than {MAX_OPTIONS} options: {rest[:80]}")
        rest = more[0] if more else ""
    # With quotes or \ in it, an option is a word for some tools and an option for others.
    if re.sub(r"[\"'\\]", "", re.split(r"[ \t]", rest, maxsplit=1)[0]).startswith("--"):
        raise NotAllowed(f"This is not understood: {rest[:120]}")
    return found, rest


def _fill(text: str, values: dict[str, str], *, needed: bool = False) -> str:
    """The text with the values of its variables. Values can be made of values, so the length is watched while it grows."""
    if len(text) > MAX_VALUE:
        raise NotAllowed(f"This value is longer than {MAX_VALUE} characters: {text[:80]}")
    parts, size, end = [], 0, 0
    for match in _VARIABLE.finditer(text):
        name = match.group(1) or match.group(3)
        value = values.get(name) or match.group(2) or ""
        if needed and not value:
            raise NotAllowed(f"FROM uses {name}, but the container file gives it no value.")
        parts += [text[end:match.start()], value]
        end, size = match.end(), size + len(parts[-2]) + len(value)
        if size > MAX_VALUE:
            raise NotAllowed(f"With its variables filled in, this value is longer than {MAX_VALUE} characters: {text[:80]}")
    parts.append(text[end:])
    if size + len(parts[-1]) > MAX_VALUE:
        raise NotAllowed(f"With its variables filled in, this value is longer than {MAX_VALUE} characters: {text[:80]}")
    return "".join(parts)


# --- checking and writing

def check(text: str, registries: tuple[str, ...], *, platform: str = "linux/amd64") -> tuple[str, list[str]]:
    """The container file as it is built, one line for each instruction, and the images to pull. Raises ``NotAllowed``."""
    if "\x00" in text:
        raise NotAllowed("The container file is not a text.")
    values = {"TARGETPLATFORM": platform, "BUILDPLATFORM": platform, "TARGETOS": "linux", "BUILDOS": "linux",
              "TARGETARCH": platform.split("/")[1], "BUILDARCH": platform.split("/")[1]}
    stages: list[str] = []
    images: list[str] = []
    result: list[str] = []
    before_from = 0

    def image(name: str) -> str:
        named = full_name(name, registries)
        if named not in images:
            images.append(named)
        return named

    def source(name: str) -> str:
        """An earlier stage by its name or number, or an image."""
        if name.isascii() and name.isdigit():
            if len(name) > 4 or name != str(int(name)) or int(name) >= len(stages) - 1:
                raise NotAllowed(f"--from={name[:60]} is not an earlier part of the container file.")
            return name
        if name.lower() in stages:
            if name.lower() == stages[-1]:
                raise NotAllowed(f"--from={name[:60]} is not an earlier part of the container file.")
            return name.lower()
        return image(name)

    for line in _lines(text):
        word, *more = re.split(r"[ \t]+", line, maxsplit=1)
        word, rest = word.upper() if word.isascii() else word, more[0] if more else ""
        if word == "ONBUILD":
            raise NotAllowed("ONBUILD is not possible here.")
        if word not in INSTRUCTIONS:
            raise NotAllowed(f"This is not an instruction of a container file: {line[:120]}")
        if not rest:
            raise NotAllowed(f"{word} has nothing behind it.")
        if not stages and word not in {"FROM", "ARG"}:
            raise NotAllowed("A container file begins with FROM.")
        options, rest = _options(rest)
        if word == "FROM":
            base, name = _from(options, rest, line)
            base = _fill(base, values, needed=True)
            if base.lower() in stages:
                base = base.lower()
            elif base != "scratch":
                base = image(base)
            if name and (name in stages or name == "scratch"):
                raise NotAllowed(f"Two parts of the container file cannot have the name {name}, and none can be named scratch.")
            stages.append(name or " ")  # A space is never a name.
            result.append(f"FROM {base}" + (f" AS {name}" if name else ""))
            continue
        if word == "RUN":
            options = [option for option in options if not _left_out(option)]
        elif word in {"COPY", "ADD"}:
            word, options, rest = _files(word, options, rest, source)
        elif word == "HEALTHCHECK":
            if wrong := next((option for option in options if not _HEALTH_OPTION.fullmatch(option)), ""):
                raise NotAllowed(f"HEALTHCHECK {wrong[:80]} is not possible.")
        elif options:
            raise NotAllowed(f"{word} {options[0][:80]} is not possible.")
        if word == "RUN" and _text_block(rest):
            raise NotAllowed(f"Text blocks with << are not possible in RUN. Join the commands with &&, or put them into a script file of the project and run that: {rest[:80]}")
        if not rest:
            raise NotAllowed(f"{word} has nothing behind its options.")
        if word == "ARG" and not stages:
            if len(rest) > MAX_VALUE:
                raise NotAllowed(f"An ARG before FROM is longer than {MAX_VALUE} characters: {rest[:80]}")
            given = re.findall(r"([A-Za-z_][A-Za-z0-9_]*)=(\"[^\"]*\"|'[^']*'|\S*)", rest)
            before_from += max(1, len(given))
            if before_from > MAX_ARGS:
                raise NotAllowed(f"The container file has more than {MAX_ARGS} ARG values before FROM.")
            for name, value in given:
                values[name] = _fill(value.strip("\"'"), values)
        result.append(" ".join([word, *options, _spaces(rest)]))
    if not stages:
        raise NotAllowed("The container file has no FROM.")
    written = "\n".join(result) + "\n"
    if _lines(written) != result:
        raise NotAllowed("The container file cannot be written in a plain way.")
    return written, images


def _from(options: list[str], rest: str, line: str) -> tuple[str, str]:
    """The image or stage, and the name of the new stage. The platform is always the one of this computer."""
    if wrong := next((option for option in options if not _PLATFORM.fullmatch(option)), ""):
        raise NotAllowed(f"FROM {wrong[:60]} is not possible.")
    parts = re.split(r"[ \t]+", rest)
    if len(parts) == 1:
        return parts[0], ""
    if len(parts) != 3 or parts[1].upper() != "AS" or not _STAGE.fullmatch(parts[2]):
        raise NotAllowed(f"This line is not understood: {line[:120]}")
    return parts[0], parts[2].lower()


def _left_out(option: str) -> bool:
    """True for an option of RUN that the build does not need. Every other one is refused."""
    if option == "--network=default":
        return True  # The build has one network, the closed one.
    name, _, value = option.partition("=")
    if name != "--mount":
        raise NotAllowed(f"RUN {option[:80]} is not possible.")
    seen: dict[str, str] = {}
    for item in value.split(","):
        key, equals, text = item.partition("=")
        if key in seen or equals and (not _MOUNT_VALUE.fullmatch(text) or ".." in text) or not equals and key not in _MOUNT_WORDS:
            raise NotAllowed(f"RUN {option[:120]} is not possible. Only simple cache and tmpfs mounts are.")
        seen[key] = text
    if not seen.keys() <= _MOUNT_KEYS.get(seen.get("type", "bind"), set()):
        raise NotAllowed(f"RUN {option[:120]} is not possible. Only cache and tmpfs mounts are. Bring files in with COPY; a build gets no secrets.")
    return True


def _text_block(rest: str) -> bool:
    """Whether << may begin a text block. Shifts such as $((1 << 4)) and <<< are told apart; anything that is not clear counts as one."""
    for word in re.finditer(r"[^ \t]+", rest):
        clear = word.start() + len(_BLOCK_WORD.match(word.group()).group())  # type: ignore[union-attr]
        for found in re.finditer(r"(?<!<)<<(?!<)", word.group()):
            start, end = word.start() + found.start(), word.start() + found.end()
            # Up to ``clear`` the word has nothing but a number: that is how a text block begins, unless a space follows.
            if not _SHIFT.match(rest, end) or start <= clear and rest[end] not in " \t":
                return True
    return False


def _files(word: str, options: list[str], rest: str, source) -> tuple[str, list[str], str]:
    kept, seen = [], set()
    for option in options:
        name, equals, value = option.partition("=")
        if name in seen:
            raise NotAllowed(f"{word} has {name[:60]} twice.")
        seen.add(name)
        if name == "--from" and word == "COPY":
            kept.append(f"--from={source(value)}")
        elif name in _COPY_OPTIONS:
            if not _COPY_OPTIONS[name].fullmatch(value):
                raise NotAllowed(f"{word} {option[:80]} is not possible. Write plain names or numbers, without variables.")
            kept.append(option)
        elif option not in {"--link", "--link=true", "--link=false"}:  # This one only changes how layers are stored.
            raise NotAllowed(f"{word} {option[:80]} is not possible.")
    if "<<" in rest:
        raise NotAllowed(f"Text blocks with << are not possible in {word}. Put the text into a file of the project: {rest[:80]}")
    if word == "ADD":
        return "COPY", kept, _added(rest)
    if rest.startswith("["):
        try:
            names = json.loads(rest)
        except (ValueError, RecursionError):
            names = None
        if not isinstance(names, list) or not all(isinstance(item, str) and item.isprintable() for item in names):
            raise NotAllowed(f"This line is not understood: COPY {rest[:120]}")
        rest = json.dumps(names, ensure_ascii=False)
    else:
        names = re.split(r"[ \t]+", rest)
        rest = " ".join(names)
    if len(names) < 2 or any("://" in item or item.startswith(("git@", "--")) for item in names):
        raise NotAllowed(f"COPY needs files of the project and a place for them: {rest[:120]}")
    return "COPY", kept, rest


def _added(rest: str) -> str:
    """ADD is written as COPY. That means the same for files and folders of the project, but not for archives."""
    names = re.split(r"[ \t]+", rest)
    if len(names) < 2 or not all(_ADDED.fullmatch(name) for name in names) or rest.startswith("["):
        raise NotAllowed(f"ADD is only possible with simple names of files of the project, not with an address: {rest[:120]}. "
                         "Use COPY, or RUN with curl or wget and a host from the list.")
    for name in names[:-1]:
        last = name.rstrip("/").rsplit("/", 1)[-1]
        if name.startswith("/") or ".." in name.split("/"):
            raise NotAllowed(f"ADD {name[:80]} is not a plain path inside the project. Use COPY.")
        if _ARCHIVE.search(last):
            raise NotAllowed(f"ADD {name[:80]} would unpack an archive, and that is not possible here. Use COPY, and unpack it with RUN tar.")
        if re.search(r"[*?\[\]]", last.rsplit(".", 1)[-1] if "." in last else last):
            raise NotAllowed(f"ADD {name[:80]} could also mean archives. Use COPY.")
    return " ".join(names)


def check_later(image: str, lines: list[str], registries: tuple[str, ...]) -> None:
    """Instructions that an image brings along for the next build (ONBUILD). The build tool reads them itself, so they must already be written plainly."""
    try:
        written, images = check("\n".join(["FROM scratch", *lines]), registries)
        plain = written.split("\n")[1:-1] == lines and not images and not any(line.startswith("FROM ") for line in lines)
    except NotAllowed:
        plain = False
    if not plain:
        raise NotAllowed(f"The image {image} brings its own building instructions (ONBUILD) that are not possible here. Choose another one.")
