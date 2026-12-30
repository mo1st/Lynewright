"""What a person reads before a yes to an app, in words for someone who has never seen a plan.

Every list says how much of it is not shown. A yes must never cover something that the text kept quiet about.
"""
from __future__ import annotations

from collections.abc import Iterable
import re
import shlex
from typing import Any

from execution_contracts.apps import AppCommand, AppPlan, AppStep

LINE = 340
# The parts of a plan by the words that people see.
PARTS = {
    "language": "the language", "recipe_sha256": "the language", "mode": "the way it is built", "root": "the folder of the program",
    "containerfile": "its building instructions", "build_image": "the image it is built in", "run_image": "the image it runs in",
    "system_packages": "system packages", "fetch": "the steps that fetch packages", "build": "the build steps", "build_hosts": "addresses for building",
    "kind": "the kind of program", "argv": "the start command", "port": "the port", "speaks": "how other programs talk to it",
    "speaks_path": "where it describes itself", "help_words": "the words that ask for its help", "environment": "its settings",
    "secrets": "stored credentials", "hosts": "addresses on the internet", "data_path": "the folder for its data", "health": "how its health is checked",
    "restart": "when it is started again", "limits": "limits",
}


def fitted(items: Iterable[str], *, separator: str = ", ", limit: int = LINE) -> str:
    """As many of the items as fit, and how many more there are."""
    values = [" ".join(str(item).split()) for item in items]
    shown: list[str] = []
    for value in values:
        if len(separator.join([*shown, value])) > limit:
            break
        shown.append(value)
    if not shown and values:
        shown = [cut(values[0], limit)]
    left = len(values) - len(shown)
    return separator.join(shown) + (f"{' and' if separator == ', ' else separator.rstrip() + ' and'} {left} more" if left else "")


def cut(text: str, limit: int = LINE) -> str:
    return text if len(text) <= limit else f"{text[:limit].rstrip()} … (and {len(text) - limit} more characters)"


def _step(step: AppStep) -> str:
    names = f" (with {', '.join(sorted(step.environment))})" if step.environment else ""
    return cut(shlex.join(step.argv), 160) + names


def _slot(name: str, spec: dict[str, Any]) -> str:
    """One value as it stands in the line: with the words before it, and what it is made from when nobody gives it."""
    if spec.get("switch"):
        return f"[{spec['switch']}]" if not spec.get("default") else str(spec["switch"])
    derive = spec.get("derive")
    shown = (str(derive.get("format")).replace("{value}", f"{{{derive.get('from')}}}") if isinstance(derive, dict)
             else f"{{{name}={spec['default']}}}" if "default" in spec else f"{{{name}}}")
    flag = str(spec.get("flag") or "")
    return shown if not flag else f"{flag}{'' if spec.get('joined') or flag.endswith('=') else ' '}{shown}"


def command_words(plan: AppPlan, command: AppCommand) -> str:
    """The whole line that a command starts. ``{name}`` is a value that is filled in, ``[word]`` is only there when it is chosen."""
    values = {**command.inputs, **command.params, "output": command.outputs}
    places = {word: name for name in values if (word := f"{{{name}}}") in command.argv}
    options = [_slot(name, spec) for name, spec in {**command.inputs, **command.params}.items() if f"{{{name}}}" not in places and (spec.get("flag") or spec.get("switch"))]
    words = [shlex.join(plan.argv) if plan.argv else "(what its own building instructions start)"]
    for word in command.argv:
        words += options if word == "{options}" else [_slot(places[word], values[places[word]]) if word in places else shlex.quote(word)]
    return " ".join(" ".join([*words, *([] if "{options}" in command.argv else options)]).split())


def command_lines(plan: AppPlan, commands: list[AppCommand], *, most: int = 6, limit: int = 300) -> list[str]:
    """What each command that is offered starts, and how many more there are."""
    offered = [item for item in commands if item.enabled]
    left = len(offered) - most
    return [*(f"Command {item.id}: {cut(command_words(plan, item), limit)}" for item in offered[:most]),
            *([f"And {left} more: {fitted(item.id for item in offered[most:])}. The page of the app shows them."] if left > 0 else [])]


def plan_details(plan: AppPlan, commands: list[AppCommand], *, instructions: str | None = None) -> list[str]:
    """How it is built and started. ``instructions`` is the text of its own container file, when it has one."""
    lines = [f"It is started with: {cut(' '.join(shlex.join(plan.argv).split()))}" if plan.argv else "Its own building instructions decide how it is started."]
    if plan.mode == "containerfile":
        lines.append(f"It brings its own building instructions: {plan.containerfile}. {_instructions(instructions)}")
    images = list(dict.fromkeys(item for item in (plan.build_image, plan.run_image) if item))
    if images:
        lines.append(f"It is made from: {fitted(images)}.")
    if steps := [_step(item) for item in [*plan.fetch, *plan.build]]:
        lines.append(f"Building runs: {fitted(steps, separator='; ')}")
    if plan.system_packages:
        lines.append(f"System packages: {fitted(plan.system_packages)}.")
    if plan.environment:
        lines.append(f"Settings that it receives: {fitted(sorted(plan.environment))}.")
    return lines + (command_lines(plan, commands) if plan.kind == "command" else [])


def _instructions(text: str | None) -> str:
    if text is None:
        return "They could not be read here."
    joined = re.sub(r"\\\r?\n", " ", text)
    images = re.findall(r"^\s*FROM\s+(?:--\S+\s+)*(\S+)", joined, re.I | re.M)
    runs = len(re.findall(r"^\s*RUN\s", joined, re.I | re.M))
    return f"They start from {fitted(dict.fromkeys(images), limit=160) or 'nothing'} and run {runs} step{'' if runs == 1 else 's'} of their own."


def change_words(changed: dict[str, Any], source_kind: str) -> list[str]:
    """What somebody changed by hand after Lynewright worked it out."""
    base = "the starter" if source_kind == "starter" else "what Lynewright worked out itself"
    lines = []
    if source_kind != "files" and changed.get("files"):
        lines.append(f"Files that differ from {'the starter' if source_kind == 'starter' else 'the repository'}: {fitted(changed['files'])}.")
    if changed.get("plan"):
        lines.append(f"The setup differs from {base}: {fitted(dict.fromkeys(PARTS.get(item, item) for item in changed['plan']))}.")
    return lines


def changed_parts(before: dict[str, Any], after: dict[str, Any], fields: Iterable[str]) -> list[str]:
    return sorted(name for name in fields if before.get(name) != after.get(name))


def merged_changes(before: dict[str, Any], *, files: Iterable[str] = (), plan: Iterable[str] = ()) -> dict[str, list[str]]:
    return {"files": sorted({*before.get("files", []), *files}), "plan": sorted({*before.get("plan", []), *plan})}


__all__ = ["change_words", "changed_parts", "command_lines", "command_words", "cut", "fitted", "merged_changes", "plan_details"]
