import json
import sqlite3
from pathlib import Path

import pytest

from deployer import managed_generation_export as exporter
from deployer.management_config import GenerationMember


@pytest.mark.parametrize("prefix", ["", "sha256:"])
def test_export_canonicalizes_native_image_ids_before_schema_validation(monkeypatch, prefix):
    resources = {"api": "a" * 64, "mcp": "b" * 64,
                 "data": "data", "packages": "packages", "network": "network"}
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE generations (installation, generation, phase, binding, resources)")
    db.execute("INSERT INTO generations VALUES (?,?,?,?,?)", (
        "test", "g1", "running", json.dumps({"nonce": "nonce"}), json.dumps(resources)))
    monkeypatch.setattr(exporter.supervisor, "_identity", lambda *_: ({}, Path("unused")))
    monkeypatch.setattr(exporter.supervisor, "_journal", lambda *_, **kw: db)
    monkeypatch.setattr(exporter.supervisor, "_configuration", lambda *_: (None, "digest", {}))
    monkeypatch.setattr(exporter.supervisor, "_guard", lambda *_: {})
    monkeypatch.setattr(exporter.supervisor, "_labels", lambda *_: {})
    monkeypatch.setattr(exporter.supervisor, "_observe", lambda *_: {"api": {"running": True}})
    def inspect(args):
        ids = ["a" * 64, "b" * 64] if len(args) == 5 else ["d" * 64]
        return [{"Id": cid, "Image": prefix + "c" * 64} for cid in ids]
    monkeypatch.setattr(exporter.supervisor, "_json", inspect)
    monkeypatch.setattr(exporter.ingress, "observe", lambda *_: {"status": "running", "container_id": "d" * 64})
    monkeypatch.setattr(exporter.management_generation, "runtime_digest", lambda _: "e" * 64)
    monkeypatch.setattr(exporter, "baseline_release_identity", lambda _: None)
    class PinsChecked(Exception):
        pass
    def validate_pins(**values):
        assert len(values["members"]) == 3
        for member in values["members"]:
            assert GenerationMember.model_validate(member).image_id == "sha256:" + "c" * 64
        raise PinsChecked
    monkeypatch.setattr(exporter, "ManagedGeneration", validate_pins)
    with pytest.raises(PinsChecked):
        exporter.export("test", "g1")
