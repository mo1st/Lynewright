# SPDX-License-Identifier: AGPL-3.0-or-later
"""Removes what is not needed any more. Only things with the label of this helper are looked at.

Data of apps is never removed here. Images that were downloaded from a registry stay too: they do not
belong to the helper alone.
"""
from __future__ import annotations

import json
import shutil
import time

from .config import Settings
from .journal import Journal
from .podman import LABEL_ROLE, Podman
from .run import Runner


class Cleaner:
    def __init__(self, podman: Podman, journal: Journal, runner: Runner, settings: Settings, busy):
        """``busy`` gives the beginnings of names that belong to work that is going on now."""
        self.podman, self.journal, self.runner, self.settings, self.busy = podman, journal, runner, settings, busy

    def _kept_names(self) -> set[str]:
        names: set[str] = set()
        for app in self.journal.apps():
            instance = json.loads(app["instance_json"])
            names.update(value for value in (instance.get("container"), instance.get("gate"), instance.get("network")) if value)
            names.update(instance.get("secrets", {}).values())
        return names

    def sweep(self, *, wanted: dict[str, list[str]] | None = None) -> None:
        """``busy`` is read first: something that starts meanwhile is in the new list of names or still in ``busy``."""
        self._things("secret", self.podman.remove_secret)
        for name, item in self.podman.containers().items():
            role = (item.get("Labels") or {}).get(LABEL_ROLE)
            if role in {"app", "gate", "build", "job", "work", "test"} and self._loose(name) and self._old(item.get("Created")):
                self.podman.remove_container(name)
        self._things("network", self.podman.remove_network, keep={"outside"})
        self._things("volume", self.podman.remove_volume, keep={"data"})
        self._images(wanted or {})
        doors = self.runner.folder / "doors"
        if doors.is_dir():
            for folder in doors.iterdir():
                if self._loose(folder.name) and time.time() - folder.stat().st_mtime > 300:
                    shutil.rmtree(folder, ignore_errors=True)

    def _loose(self, name: str) -> bool:
        return not any(name.startswith(start) for start in [*self.busy(), *self.runner.making]) and name not in self._kept_names()

    @staticmethod
    def _old(created) -> bool:
        """New things may belong to work that is just beginning."""
        return not isinstance(created, (int, float)) or time.time() - created > 60

    def _things(self, kind: str, remove, keep: set[str] = frozenset()) -> None:  # type: ignore[assignment]
        for item in self.podman.ours(kind):
            if item["labels"].get(LABEL_ROLE) not in keep and self._loose(item["name"]):
                remove(item["name"])

    def _images(self, wanted: dict[str, list[str]]) -> None:
        """Keeps the version in use, those the server still knows, and the last ones of each app."""
        current = {app["app_id"]: app["image_id"].removeprefix("sha256:") for app in self.journal.apps()}
        kept: dict[str, int] = {}
        rows = {}
        for row in self.journal.images():  # The newest first.
            app_id, image = row["app_id"], row["image_id"].removeprefix("sha256:")
            kept[app_id] = kept.get(app_id, 0) + 1
            if kept[app_id] > self.settings.keep_versions and image != current.get(app_id) and "sha256:" + image not in wanted.get(app_id, []):
                if self.podman.remove_image(image):
                    self.journal.drop_image(app_id, row["version_id"])
                    continue
            rows[image] = row
        layers = {}
        for row in self.journal.layers():
            if time.time() - row["used_at"] > 2 * 86_400 * self.settings.system_layer_days:
                if self.podman.remove_image(row["image_id"]):
                    self.journal.drop_layer(row["name"])
                    continue
            layers[row["image_id"]] = row
        for item in self.podman.ours("image"):
            image = str(item["name"]).removeprefix("sha256:")
            if image not in rows and image not in layers and image not in current.values() and self._old(item.get("created")) and not self.busy():
                self.podman.remove_image(image)
