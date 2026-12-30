from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

BACKEND = Path(__file__).resolve().parents[2]


def test_an_app_does_the_work_of_a_line_step(tmp_path: Path) -> None:
    env = os.environ | {
        "LYNEWRIGHT_DB_PATH": str(tmp_path / "lynewright.sqlite3"), "LYNEWRIGHT_MANAGED_MEDIA_DIR": str(tmp_path / "managed-media"),
        "LYNEWRIGHT_BOOTSTRAP_EMAIL": "apps-admin@example.test", "LYNEWRIGHT_BOOTSTRAP_PASSWORD": "test-only-placeholder-password",
        "LYNEWRIGHT_PLUGINS": "", "LYNEWRIGHT_DEMO": "0", "LYNEWRIGHT_RUNTIME_WORKER_ENABLED": "1", "LYNEWRIGHT_RUNTIME_WORKER_MODE": "embedded",
        "LYNEWRIGHT_OPERATOR_AUTOMATION_ENABLED": "0", "LYNEWRIGHT_DISABLE_BACKGROUND_SCHEDULERS": "1", "LYNEWRIGHT_TELEGRAM_ENABLED": "0",
        "LYNEWRIGHT_WORK_WATCH_INTERVAL_SECONDS": "0.02"}
    result = subprocess.run([sys.executable, str(Path(__file__).with_name("apps_line_scenario.py"))], cwd=BACKEND, env=env,
                            capture_output=True, text=True, timeout=120, check=False)
    assert result.returncode == 0, f"{result.stdout[-6000:]}\n{result.stderr[-6000:]}"
