"""Post-launch readback may see only the generation's own closed ingress running; writers stay fenced."""
from types import SimpleNamespace

import pytest

from deployer.management_generation_snapshot import SnapshotManager

MEMBERS = [SimpleNamespace(container_id=c * 64, role=r) for c, r in (("a", "api"), ("b", "mcp"), ("c", "ingress"))]


def manager(running):
    class Host:
        def observe(self, config, include_paths=False):
            return {"members": {m.container_id: {"role": m.role, "running": m.role in running} for m in MEMBERS}}
    return SnapshotManager(None, None, Host(), None), SimpleNamespace(generation=SimpleNamespace(members=MEMBERS))


def test_strict_by_default_even_for_ingress():
    snapshots, config = manager({"ingress"})
    with pytest.raises(ValueError, match="not stopped"):
        snapshots.observe(config)


def test_closed_ingress_tolerated_only_when_requested():
    snapshots, config = manager({"ingress"})
    assert snapshots.observe(config, closed_ingress_may_run=True)["members"]


@pytest.mark.parametrize("running", [{"api"}, {"mcp"}, {"api", "ingress"}])
def test_writers_are_never_tolerated(running):
    snapshots, config = manager(running)
    with pytest.raises(ValueError, match="not stopped"):
        snapshots.observe(config, closed_ingress_may_run=True)


def test_unregistered_running_container_is_not_tolerated():
    snapshots, config = manager(set())
    class Host:
        def observe(self, config, include_paths=False):
            return {"members": {"d" * 64: {"role": "ingress", "running": True}}}
    snapshots.host = Host()
    with pytest.raises(ValueError, match="not stopped"):
        snapshots.observe(config, closed_ingress_may_run=True)
