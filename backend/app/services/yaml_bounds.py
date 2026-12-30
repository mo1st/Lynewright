"""Reads YAML and JSON of strangers without letting a small text become a very large one.

In YAML a part can be named once (an anchor) and then be used again and again. A few lines can so stand for
millions of parts. Here such a text is measured in its written-out form before anything is made from it.
"""
from __future__ import annotations

from typing import Any

import yaml

MAX_NUMBER_CHARS = 100


class TooLarge(ValueError):
    """The written-out form is larger than allowed, or a part contains itself."""


def written_size(value: Any, known: dict[int, int | None] | None = None) -> int:
    """About as many characters as ``value`` has when it is written as JSON; each shared part is only visited once.

    ``known`` keeps the sizes between calls, as long as nobody changes or drops the measured value.
    """
    known = {} if known is None else known
    if isinstance(value, str):
        return len(value) + 2
    if not isinstance(value, (dict, list, tuple)):
        return 4
    found = known.get(id(value), 0)
    if found is None:
        raise TooLarge("A part contains itself.")
    if not found:
        known[id(value)] = None
        found = 2 + len(value)
        if isinstance(value, dict):
            found += sum(len(key) + 2 if isinstance(key, str) else 4 for key in value)
        for item in value.values() if isinstance(value, dict) else value:
            found += len(item) + 2 if isinstance(item, str) else written_size(item, known)
        known[id(value)] = found
    return found


def _node_size(node: yaml.Node, known: dict[int, int | None]) -> int:
    if isinstance(node, yaml.ScalarNode):
        if len(node.value) > MAX_NUMBER_CHARS and node.tag != "tag:yaml.org,2002:str":
            raise TooLarge("A number is too long.")
        return len(node.value) + 2
    found = known.get(id(node), 0)
    if found is None:
        raise TooLarge("A part contains itself.")
    if not found:
        known[id(node)] = None
        parts = [part for pair in node.value for part in pair] if isinstance(node, yaml.MappingNode) else node.value
        found = known[id(node)] = 2 + sum(_node_size(part, known) + 1 for part in parts)
    return found


def load_yaml(text: str, *, most: int, loader: Any = yaml.SafeLoader) -> Any:
    """Like ``yaml.safe_load``, but raises ``TooLarge`` when the written-out form has more than ``most`` characters."""
    reader = loader(text)
    try:
        node = reader.get_single_node()
        if node is None:
            return None
        if _node_size(node, {}) > most:
            raise TooLarge("It repeats its parts too often.")
        return reader.construct_document(node)
    except RecursionError as exc:
        raise TooLarge("It is nested too deeply.") from exc
    finally:
        reader.dispose()
