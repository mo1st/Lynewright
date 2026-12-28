"""Database identity challenge for the isolated first-party release probe only."""
from __future__ import annotations

from contextlib import closing
import hashlib
import hmac
import json
import os
from pathlib import Path
import re

from starlette.responses import JSONResponse


def private_database_identity(request, connection_factory=None):
    nonce = os.environ.get("LYNEWRIGHT_PRIVATE_RELEASE_NONCE", "")
    supplied = request.headers.get("x-lynewright-private-probe", "")
    if (os.environ.get("LYNEWRIGHT_ENV") != "development" or not re.fullmatch(r"[a-f0-9]{64}", nonce)
            or not re.fullmatch(r"[a-f0-9]{64}", supplied) or not hmac.compare_digest(supplied, nonce)):
        return JSONResponse({"detail": "Not found"}, status_code=404, headers={"Cache-Control": "no-store"})
    try:
        if connection_factory is None:
            from app.database import get_connection
            connection = closing(get_connection())
        else:
            connection = connection_factory()
        with connection as db:
            names = [str(row[2]) for row in db.execute("PRAGMA database_list").fetchall() if row[1] == "main"]
            if len(names) != 1 or not names[0]:
                raise ValueError("Database unavailable")
            path = Path(names[0]).resolve()
            info = path.stat()
        value = json.dumps({"device": info.st_dev, "inode": info.st_ino}, sort_keys=True, separators=(",", ":")).encode()
        return JSONResponse({"protocol": "lynewright.private-database.v1",
            "nonce_sha256": hashlib.sha256(nonce.encode()).hexdigest(),
            "database_identity_sha256": hashlib.sha256(value).hexdigest(),
            "database_location_sha256": hashlib.sha256(str(path).encode()).hexdigest()},
            headers={"Cache-Control": "no-store"})
    except Exception:
        return JSONResponse({"detail": "Private database unverified"}, status_code=503, headers={"Cache-Control": "no-store"})
