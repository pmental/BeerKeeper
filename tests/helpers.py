"""Running the app (and the mock SSO provider) in separate processes, for
tests that need their own settings or a restart."""
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager

import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROVIDER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "oidc_provider.py")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_until_up(url: str, proc: subprocess.Popen, log_path: str | None = None) -> None:
    for _ in range(80):
        if proc.poll() is not None:
            log = open(log_path).read() if log_path else ""
            raise RuntimeError(f"process exited before {url} came up:\n{log[-2000:]}")
        try:
            httpx.get(url, timeout=2)
            return
        except httpx.HTTPError:
            time.sleep(0.25)
    raise RuntimeError(f"{url} never came up")


@contextmanager
def running_app(data_dir: str, env: dict | None = None):
    """The app under uvicorn on a free port. Yields (base_url, log_path)."""
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    full_env = dict(
        os.environ,
        CELLAR_DATA_DIR=data_dir,
        CELLAR_SECRET_KEY="test-suite-secret-key-0123456789abcdef",
        CELLAR_LOG_LEVEL="info",
        CELLAR_BASE_URL=base,
    )
    full_env.update(env or {})
    log_path = os.path.join(data_dir, f"app-{port}.log")
    with open(log_path, "w") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port)],
            cwd=ROOT,
            env=full_env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    try:
        wait_until_up(base + "/api/health", proc, log_path)
        yield base, log_path
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@contextmanager
def running_provider(mode_file: str):
    """The mock SSO provider on a free port. Yields its issuer URL."""
    port = free_port()
    issuer = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [sys.executable, PROVIDER, str(port), mode_file],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_until_up(issuer + "/.well-known/openid-configuration", proc)
        yield issuer
    finally:
        proc.terminate()
        proc.wait(timeout=10)
