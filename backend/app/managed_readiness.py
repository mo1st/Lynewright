"""Opt-in authenticated, read-only identity challenge for a private supervisor."""
from contextlib import closing
import hashlib
import hmac
import json
import os
from pathlib import Path
import re

from starlette.responses import JSONResponse


def challenge(request, role, connection_factory=None):
    key = os.environ.get('LYNEWRIGHT_MANAGED_READINESS_KEY', '')
    nonce = request.headers.get('x-lynewright-readiness-nonce', '')
    supplied = request.headers.get('x-lynewright-readiness-mac', '')
    message = (role + ':' + nonce).encode('ascii', 'ignore')
    valid = (os.environ.get('LYNEWRIGHT_ENV') == 'production' and role in {'api', 'mcp'}
             and re.fullmatch(r'[A-Za-z0-9_-]{32,128}', key) and re.fullmatch(r'[a-f0-9]{64}', nonce)
             and re.fullmatch(r'[a-f0-9]{64}', supplied)
             and hmac.compare_digest(supplied, hmac.new(key.encode(), message, hashlib.sha256).hexdigest()))
    if not valid:
        return JSONResponse({'detail': 'Not found'}, status_code=404, headers={'Cache-Control': 'no-store'})
    try:
        if connection_factory is None:
            from app.database import get_connection
            connection = closing(get_connection())
        else:
            connection = connection_factory()
        with connection as db:
            paths = [str(row[2]) for row in db.execute('PRAGMA database_list').fetchall() if row[1] == 'main']
        if len(paths) != 1 or not paths[0]:
            raise ValueError
        database = Path(paths[0]).resolve()
        info = database.stat()
        from app.config import get_settings
        from app.services.integration_artifacts import _managed_media_root
        packages = get_settings().packages_dir.resolve()
        media = _managed_media_root()
        if not packages.is_dir() or not media.is_dir():
            raise ValueError
        def identity(path):
            if identity_protocol == 'lynewright.ext4-storage-object.v2':
                from app.storage_identity import identity_digest
                return identity_digest(path)
            item = path.stat()
            return hashlib.sha256(json.dumps({'device': item.st_dev, 'inode': item.st_ino},
                sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        identity_protocol = os.environ.get('LYNEWRIGHT_STORAGE_IDENTITY_PROTOCOL', 'device-inode.v1')
        if identity_protocol not in {'device-inode.v1', 'lynewright.ext4-storage-object.v2'}:
            raise ValueError('Unsupported storage identity protocol')
        value = {'protocol': 'lynewright.managed-readiness.v2' if identity_protocol == 'lynewright.ext4-storage-object.v2' else 'lynewright.managed-readiness.v1', 'role': role, 'nonce': nonce,
                 'database_path_sha256': hashlib.sha256(str(database).encode()).hexdigest(),
                 'database_identity_sha256': identity(database),
                 'media_path_sha256': hashlib.sha256(str(media).encode()).hexdigest(),
                 'media_identity_sha256': identity(media),
                 'packages_path_sha256': hashlib.sha256(str(packages).encode()).hexdigest(),
                 'packages_identity_sha256': identity(packages)}
        body = json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
        value['response_mac'] = hmac.new(key.encode(), body, hashlib.sha256).hexdigest()
        return JSONResponse(value, headers={'Cache-Control': 'no-store'})
    except Exception:
        return JSONResponse({'detail': 'Readiness unavailable'}, status_code=503, headers={'Cache-Control': 'no-store'})
