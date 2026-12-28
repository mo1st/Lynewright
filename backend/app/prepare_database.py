"""Bring the database to this version before the servers start: ``python -m app.prepare_database``.

The servers do the same when they start. Doing it first, once, keeps a slow index from being built
while a user waits. Every change is an addition, so the version that still runs is not disturbed.
"""
from __future__ import annotations

import time


def prepare() -> float:
    from app.database import init_db
    from app.services.attention import AttentionService
    from app.services.platform_services import DEFAULT_TENANT_ID

    began = time.monotonic()
    init_db()
    AttentionService(tenant_id=DEFAULT_TENANT_ID)
    return time.monotonic() - began


if __name__ == "__main__":
    print(f"database ready in {prepare():.1f} s")
