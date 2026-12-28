"""Run with ``python -m executor.main`` after installing executor dependencies."""
from __future__ import annotations

import os

import uvicorn


if __name__ == "__main__":
    uvicorn.run(
        "executor.app:app",
        host=os.getenv("LYNEWRIGHT_EXECUTOR_BIND", "127.0.0.1"),
        port=int(os.getenv("LYNEWRIGHT_EXECUTOR_PORT", "8090")),
        workers=1,
        proxy_headers=False,
        access_log=False,
    )

