"""Persistent identity for Linux ext4 objects; observation, not authorization."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys


PROTOCOL = 'lynewright.ext4-storage-object.v2'


def _kernel_text(path, limit):
    with open(path, 'rb') as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('Storage mount inventory exceeds limit')
    return raw.decode('ascii')


def _mount(fd, device):
    info = _kernel_text(f'/proc/self/fdinfo/{fd}', 4096)
    ids = re.findall(r'^mnt_id:\s*([0-9]+)\s*$', info, re.MULTILINE)
    if len(ids) != 1 or int(ids[0]) <= 0:
        raise ValueError('Storage mount identity unavailable')
    lines = _kernel_text('/proc/self/mountinfo', 1048576).splitlines()
    if len(lines) > 4096:
        raise ValueError('Storage mount inventory exceeds limit')
    found = []
    for line in lines:
        before, separator, after = line.partition(' - ')
        fields, filesystem = before.split(), after.split()
        if fields and fields[0] == ids[0]:
            if (not separator or len(fields) < 6 or len(filesystem) != 3
                    or fields[2] != f'{os.major(device)}:{os.minor(device)}'
                    or filesystem[0] != 'ext4'):
                raise ValueError('Persistent storage identity requires a verified ext4 mount')
            found.append(fields[0])
    if len(found) != 1:
        raise ValueError('Storage mount identity unavailable')


def _same_object(info):
    # Device numbers remain useful within an operation, but must not become durable identity.
    return info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid, info.st_nlink


def observe(path):
    """Return a versioned filesystem/inode identity, stable across device renumbering.

    This neither validates ownership policy nor proves content integrity. Callers
    must separately bind the installation, volume/runtime, grants and approvals.
    """
    if sys.platform != 'linux' or not hasattr(os, 'fstatvfs'):
        raise ValueError('Persistent storage identity requires Linux ext4')
    path = Path(path)
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError('Unsafe persistent storage path')
    before = path.lstat()
    if not (stat.S_ISREG(before.st_mode) or stat.S_ISDIR(before.st_mode)):
        raise ValueError('Unsupported persistent storage object')
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    fd = os.open(path, flags)
    try:
        opened = os.fstat(fd)
        if _same_object(opened) != _same_object(before):
            raise ValueError('Storage object changed during observation')
        _mount(fd, opened.st_dev)
        fsid = os.fstatvfs(fd).f_fsid
        if type(fsid) is not int or not 0 < fsid < 2 ** 64 or opened.st_ino <= 0:
            raise ValueError('Persistent filesystem identity unavailable')
        if (os.fstatvfs(fd).f_fsid != fsid or _same_object(os.fstat(fd)) != _same_object(opened)
                or _same_object(path.lstat()) != _same_object(opened)):
            raise ValueError('Storage object changed during observation')
        return {'protocol': PROTOCOL, 'filesystem': 'ext4', 'filesystem_id': f'{fsid:016x}',
                'inode': opened.st_ino, 'kind': 'directory' if stat.S_ISDIR(opened.st_mode) else 'file'}
    finally:
        os.close(fd)


def identity_digest(path):
    return hashlib.sha256(json.dumps(observe(path), sort_keys=True, separators=(',', ':')).encode()).hexdigest()
