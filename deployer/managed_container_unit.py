"""Render a fixed-CID rootless service without adopting an external conmon PID."""
import re

from deployer.container_runtime import podman_path


def unit_body(container_id: str, runtime_uid: int, runtime_account: str) -> bytes:
    if (not isinstance(container_id, str) or not re.fullmatch(r'[a-f0-9]{64}', container_id)
            or type(runtime_uid) is not int or not 1000 <= runtime_uid <= 2147483647
            or not isinstance(runtime_account, str)
            or not re.fullmatch(r'lynewright-[a-z][a-z0-9-]{0,47}', runtime_account)):
        raise ValueError('Invalid dedicated container service identity')
    podman = podman_path()
    # A local wait process can supervise an already-running container; conmon may belong to another scope.
    return ("[Unit]\nDescription=Lynewright fixed container lifecycle\n\n"
            "[Service]\nType=simple\nEnvironment=PODMAN_SYSTEMD_UNIT=%n\n"
            f"Environment=HOME=/home/{runtime_account}\nEnvironment=USER={runtime_account}\n"
            f"Environment=LOGNAME={runtime_account}\nEnvironment=XDG_RUNTIME_DIR=/run/user/{runtime_uid}\n"
            f"Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{runtime_uid}/bus\n"
            "Environment=PATH=/usr/bin:/bin\n"
            f"ExecStartPre={podman} start {container_id}\n"
            f"ExecStart={podman} wait {container_id}\n"
            f"ExecStop={podman} stop --time=30 {container_id}\n"
            # Podman's wait client exits 1 when cancelled during stop; an ended monitor is never active.
            "SuccessExitStatus=1\nRestart=no\nUMask=0077\nTimeoutStartSec=30\nTimeoutStopSec=45\n\n"
            "[Install]\nWantedBy=default.target\n").encode('ascii')
