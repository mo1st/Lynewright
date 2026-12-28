"""Host-derived ceilings never starve the host and never shrink existing limits."""
import pytest

from deployer import host_resources
from deployer.host_resources import GIB, host_ceilings


def meminfo(tmp_path, total_bytes):
    path = tmp_path / "meminfo"
    path.write_text(f"MemTotal:       {total_bytes // 1024} kB\nMemFree:        1 kB\n", encoding="ascii")
    return path


def ceilings(tmp_path, monkeypatch, *, memory, cpus=4, free_disk=110_000_000_000, **floors):
    monkeypatch.setattr(host_resources, "_cpu_count", lambda: cpus)
    monkeypatch.setattr(host_resources.shutil, "disk_usage", lambda path: type("U", (), {"free": free_disk})())
    values = dict(floor_container_memory=GIB, floor_total_memory=2 * GIB, floor_cpu_millis=2000,
                  floor_image_bytes=GIB, floor_build_disk=2_000_000_000) | floors
    return host_ceilings(disk_path=tmp_path, meminfo=meminfo(tmp_path, memory), **values)


def test_eight_gib_host_keeps_three_gib_reserve(tmp_path, monkeypatch):
    monkeypatch.delenv("LYNEWRIGHT_SOURCE_HOST_RESERVED_MEMORY_BYTES", raising=False)
    result = ceilings(tmp_path, monkeypatch, memory=8 * GIB)
    assert result.host_memory_bytes == 8 * GIB
    assert result.container_memory_bytes == 5 * GIB
    assert result.total_memory_bytes == 5 * GIB
    assert result.cpu_millis == 4000
    assert result.build_disk_bytes == 5 * GIB  # tmpfs workspace follows spare RAM, not disk
    assert result.companion_image_bytes == 8 * GIB


def test_reserve_is_configurable_and_bounded(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_SOURCE_HOST_RESERVED_MEMORY_BYTES", str(4 * GIB))
    assert ceilings(tmp_path, monkeypatch, memory=8 * GIB).container_memory_bytes == 4 * GIB
    monkeypatch.setenv("LYNEWRIGHT_SOURCE_HOST_RESERVED_MEMORY_BYTES", "1024")
    with pytest.raises(RuntimeError, match="512 MiB"):
        ceilings(tmp_path, monkeypatch, memory=8 * GIB)


def test_small_or_unreadable_host_keeps_configured_defaults(tmp_path, monkeypatch):
    monkeypatch.delenv("LYNEWRIGHT_SOURCE_HOST_RESERVED_MEMORY_BYTES", raising=False)
    result = ceilings(tmp_path, monkeypatch, memory=2 * GIB, cpus=1, free_disk=0)
    assert result.container_memory_bytes == GIB
    assert result.total_memory_bytes == 2 * GIB
    assert result.cpu_millis == 2000
    assert result.companion_image_bytes == GIB
    assert result.build_disk_bytes == 2_000_000_000


def test_cpu_and_memory_stay_within_protocol_caps(tmp_path, monkeypatch):
    monkeypatch.delenv("LYNEWRIGHT_SOURCE_HOST_RESERVED_MEMORY_BYTES", raising=False)
    result = ceilings(tmp_path, monkeypatch, memory=64 * GIB, cpus=32)
    assert result.container_memory_bytes == 8 * GIB
    assert result.total_memory_bytes == 16 * GIB
    assert result.cpu_millis == 8000
