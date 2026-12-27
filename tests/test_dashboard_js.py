"""Run the dependency-free Node DOM harness for dashboard behavior."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def test_dashboard_js_behavior():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    done = subprocess.run(
        [node, str(ROOT / "tests" / "dashboard_js_test.mjs")],
        cwd=str(ROOT), capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert "dashboard_js_ok" in done.stdout
