"""Runs tests/browser/uploads.js against a fresh app. Skipped unless
Node.js and Playwright (with a browser) are installed."""
import os
import shutil
import subprocess

import pytest

from helpers import running_app

BROWSER_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "browser")
SCRIPT = os.path.join(BROWSER_DIR, "uploads.js")


def _playwright_available() -> bool:
    if not shutil.which("node"):
        return False
    probe = subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, cwd=BROWSER_DIR)
    return probe.returncode == 0


@pytest.mark.skipif(not _playwright_available(), reason="needs Node.js and Playwright")
def test_upload_flows_in_a_browser(tmp_path):
    with running_app(str(tmp_path)) as (base, _):
        result = subprocess.run(["node", SCRIPT, base], capture_output=True, text=True, timeout=300)
    print(result.stdout)
    assert result.returncode == 0, result.stdout + result.stderr
