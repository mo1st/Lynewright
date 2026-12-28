import pytest

from deployer import managed_container_unit
from deployer.managed_container_unit import unit_body


@pytest.fixture(autouse=True)
def default_runtime(monkeypatch):
    # Hermetic: a host's real runtime pin must not change these expectations.
    monkeypatch.setattr(managed_container_unit, 'podman_path', lambda: '/usr/bin/podman')


def test_unit_uses_the_verified_runtime_pin(monkeypatch):
    monkeypatch.setattr(managed_container_unit, 'podman_path', lambda: '/opt/pinned/bin/podman')
    unit = unit_body('b' * 64, 21001, 'lynewright-test-probe').decode('ascii')
    assert '/usr/bin/podman' not in unit
    assert all(line.startswith('Exec') and '=/opt/pinned/bin/podman ' in line
               for line in unit.splitlines() if line.startswith('Exec'))


def test_unit_monitors_wait_process_and_keeps_commands_pinned_to_one_container():
    cid = 'a' * 64
    unit = unit_body(cid, 21001, 'lynewright-test-probe').decode('ascii')
    commands = [line for line in unit.splitlines() if line.startswith('Exec')]
    assert commands == [f'ExecStartPre=/usr/bin/podman start {cid}',
                        f'ExecStart=/usr/bin/podman wait {cid}',
                        f'ExecStop=/usr/bin/podman stop --time=30 {cid}']
    assert 'Type=simple\n' in unit and 'Restart=no\n' in unit
    assert 'SuccessExitStatus=1\n' in unit and 'RemainAfterExit=' not in unit
    assert all(not line.startswith(('ExecStartPre=-', 'ExecStop=-')) for line in commands)
    assert 'PIDFile=' not in unit and '--attach' not in unit
    assert 'XDG_RUNTIME_DIR=/run/user/21001\n' in unit


@pytest.mark.parametrize('cid,uid,account', [
    ('a' * 63, 21001, 'lynewright-test'), ('a' * 64 + '\n', 21001, 'lynewright-test'),
    ('a' * 64, 0, 'lynewright-test'), ('a' * 64, True, 'lynewright-test'),
    ('a' * 64, 21001, 'root'), ('a' * 64, 21001, 'lynewright-x\nExecStart=bad'),
    ('a' * 64, 21001, 'lynewright-%n'),
])
def test_unit_rejects_unscoped_or_injected_identity(cid, uid, account):
    with pytest.raises(ValueError):
        unit_body(cid, uid, account)
