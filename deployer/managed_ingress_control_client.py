"""Fixed stdin-only client for the container-local ingress controller."""
import json
import os
from pathlib import Path
import socket
import stat
import struct
import sys

path = Path('/tmp/lynewright-ingress/control.sock')
try:
    raw = sys.stdin.buffer.read(16385)
    if not raw or len(raw) > 16384 or b'\n' in raw:
        raise ValueError('request')
    json.loads(raw)
    parent, before = path.parent.lstat(), path.lstat()
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or stat.S_IMODE(parent.st_mode) != 0o700
            or not stat.S_ISSOCK(before.st_mode) or before.st_uid != os.getuid() or stat.S_IMODE(before.st_mode) != 0o600):
        raise ValueError('socket')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(35)
        connection.connect(str(path))
        _, uid, _ = struct.unpack('3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))
        after = path.lstat()
        if uid != os.getuid() or (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            raise ValueError('peer')
        connection.sendall(raw + b'\n')
        received = bytearray()
        while not received.endswith(b'\n') and len(received) <= 8192:
            part = connection.recv(8193 - len(received))
            if not part:
                break
            received.extend(part)
        if len(received) > 8192 or not received.endswith(b'\n'):
            raise ValueError('response')
        json.loads(received)
        sys.stdout.buffer.write(received)
except Exception:
    raise SystemExit('Ingress controller unavailable') from None
