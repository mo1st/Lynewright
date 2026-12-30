# SPDX-License-Identifier: AGPL-3.0-or-later
"""The rules for the words of a command are one file, used by the server and by the helper."""
from __future__ import annotations

import importlib.util
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PLACES = (_HERE / "app_command_words.py", _HERE.parent / "backend" / "app" / "services" / "app_command_words.py")


def _load():
    for place in _PLACES:
        if place.is_file():
            # Loaded from its file, so the helper does not need the packages of the server.
            description = importlib.util.spec_from_file_location("lynewright_app_command_words", place)
            module = importlib.util.module_from_spec(description)  # type: ignore[arg-type]
            description.loader.exec_module(module)  # type: ignore[union-attr]
            return module
    raise ImportError("The file app_command_words.py is missing. Install the app helper again.")


words = _load()
