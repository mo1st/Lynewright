from __future__ import annotations

from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[3]
SOCKET = "/run/lw-vps-reader/reader.sock"
SOCKET_DIR = "/run/lw-vps-reader"


def test_override_is_mcp_only_and_read_only() -> None:
    override = yaml.safe_load(
        (ROOT / "deploy/vps-reader/compose.vps-reader.override.yml").read_text(
            encoding="utf-8"
        )
    )

    assert set(override["services"]) == {"mcp"}
    mcp = override["services"]["mcp"]
    assert mcp["environment"] == {
        "LYNEWRIGHT_VPS_READER_SOCKET": SOCKET,
        "LYNEWRIGHT_VPS_MODE": "readonly",
    }
    assert mcp["volumes"] == [
        {
            "type": "bind",
            "source": SOCKET_DIR,
            "target": SOCKET_DIR,
            "read_only": True,
        }
    ]
    assert {"ports", "privileged", "cap_add", "cap_drop", "devices"}.isdisjoint(mcp)
    assert set(mcp) == {"environment", "volumes"}



def test_staging_override_binds_staging_reader_only() -> None:
    data = yaml.safe_load((ROOT / "deploy/vps-reader/compose.vps-reader.staging.override.yml").read_text(encoding="utf-8"))
    assert set(data["services"]) == {"mcp"}
    mcp = data["services"]["mcp"]
    assert set(mcp) == {"environment", "volumes"}  # no user/cap changes: mcp stays 1000:1000
    assert mcp["environment"] == {"LYNEWRIGHT_VPS_READER_SOCKET": SOCKET, "LYNEWRIGHT_VPS_MODE": "readonly"}
    assert mcp["volumes"] == [{"type": "bind", "source": "/run/lw-vps-reader-staging", "target": SOCKET_DIR, "read_only": True}]


def test_staging_reader_units_exclude_production() -> None:
    service = (ROOT / "deploy/vps-reader/lw-vps-reader-staging.service").read_text(encoding="utf-8")
    socket = (ROOT / "deploy/vps-reader/lw-vps-reader-staging.socket").read_text(encoding="utf-8")
    policy = (ROOT / "deploy/vps-reader/policy.staging.template.json").read_text(encoding="utf-8")
    assert "/home/lynewright/production" not in service and "/srv/lw-ro/production" not in service
    assert "--allow-peer-uid 100999" in service and "--allow-peer-uid 1000 " not in service
    assert "StateDirectory=lw-vps-reader-staging" in service
    assert "ListenStream=/run/lw-vps-reader-staging/reader.sock" in socket and "SocketMode=0600" in socket
    assert "production" not in policy and "lynewright-workers" not in policy
